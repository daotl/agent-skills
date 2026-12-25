"""CE code-review artifact binding, failure normalization, and delivery recovery."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex


def artifact_scope_id(d, meta, run_dir, identity):
    route, _, _ = d.pr.active_route_context(d)
    patch = {key: value for key, value in meta.items() if key != 'ce_artifacts'}
    inputs = [patch, d.load('scope'), d.stage('code_review'), route, str(Path.cwd()),
              str(d.file_for('review-patch').resolve()), run_dir, identity]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def new_binding(d, meta, *, previous_run=None):
    created = d.rtp.create_private_review_run(d, previous_run=previous_run)
    if created is None:
        return None
    run_dir, identity = created
    return dict(run_dir=run_dir, scope_id=artifact_scope_id(d, meta, run_dir, identity))


def check_binding(d, meta, binding):
    d.require(isinstance(binding, dict), 'review artifact binding changed')
    run_dir = binding.get('run_dir')
    identity = d.rtp.private_run_identity(d, run_dir)
    d.require(identity is not None and binding.get('scope_id') == artifact_scope_id(d, meta, run_dir, identity),
              'unsafe or changed review artifact directory or scope')
    return run_dir


def artifact_note(d, meta, retry):
    if retry is None and 'ce_artifacts' not in meta:
        binding = new_binding(d, meta)
        if binding is None:
            return '\nNo private CE run directory available; stop and report a prerequisite blocker.'
        # The patch records initial dispatch only. During recovery the token-bound
        # recovery record is the sole authority, so a failed render cannot rebind it.
        d._write_patch_metadata(d._require_safe_review_patch_meta_path(), {**meta, 'ce_artifacts': binding})
        run_dir = binding['run_dir']
    else:
        binding = retry['binding'] if retry else meta.get('ce_artifacts')
        run_dir = check_binding(d, meta, binding)
        if not retry or not retry['reviewers']:
            # Rendering a method twice must not detach evidence from its pending receipt.
            fd = os.open(run_dir, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
            try:
                d.require(not os.listdir(fd), 'CE run directory not empty; inspect the original review before retrying')
            finally:
                os.close(fd)
    args = ['artifact_delivery:auto', d._format_review_token('run_dir', run_dir),
            d._format_review_token('scope_id', binding['scope_id'])]
    if retry and retry['reviewers']:
        args.append(d._format_review_token('retry_reviewers', ','.join(retry['reviewers'])))
    root = shlex.quote(str(Path(run_dir).parent.parent))
    return ('\nAdditional ce-code-review arguments: `' + ' '.join(args) + '`.'
            f' Prefix every peer-job-runner.py command (start, status, wait, result, reap) with `env CE_PEER_JOBS_ROOT={root}`.'
            ' Use --no-sweep on start to preserve sibling runs. Diagnose and clean up only this run’s jobs.')


def valid_missing_reviewers(reviewers):
    return (isinstance(reviewers, list) and bool(reviewers) and all(
        isinstance(r, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', r) for r in reviewers)
        and len(set(reviewers)) == len(reviewers))


def normalize_failure(report, binding):
    """Translate CE's failed status/reason, never infer failures from findings or peer stderr."""
    wire = report.get('artifact_failure') or report
    if not isinstance(wire, dict) or wire.get('status') != 'failed' or not isinstance(wire.get('reason'), str):
        return report, None
    match = re.fullmatch(r'(artifact_write_denied|artifact_incomplete)(?: missing_reviewers=(.*))?', wire['reason'])
    if not match:
        return report, None
    missing = match[2].split(',') if match[2] else []
    failure = {'failure_class': match[1], 'missing_reviewers': missing}
    if isinstance(binding, dict):
        failure.update(run_dir=binding.get('run_dir'), scope_id=binding.get('scope_id'))
    retry_binding = binding if valid_missing_reviewers(missing) and isinstance(binding, dict) else None
    return {**report, 'coverage_complete': False, 'artifact_failure': failure}, retry_binding


def ce_recovery(d, token, *, fresh=False):
    d.require(d.pending_review('code') and d.stage_adapter('code_review') == 'ce-code-review',
              'no stopped CE code review')
    d.require(token == d.recovery_context(), 'review inputs changed; repeat recovery review')
    if d.file_for('replacement').exists():
        d.require(fresh, 'replacement exists; stale replacements require a fresh review')
        d.require(d.load('replacement').get('token') != token, 'complete replacement already supplied')
    return d.load('recovery')


def fresh_review_artifacts(d, token):
    """Start a separate CE run without clearing the stopped receipt gate."""
    with d.review_writer():
        record = ce_recovery(d, token, fresh=True)
        failure = (record.get('report') or {}).get('artifact_failure')
        previous = record.get('fresh_ce_run') or failure
        previous_run = previous.get('run_dir') if isinstance(previous, dict) else None
        binding = new_binding(d, d.verified_review_patch_metadata(), previous_run=previous_run)
        d.require(binding, 'no private CE run directory available; resolve prerequisites')
        prompt = d._review_stage('code_review', d.stage('code_review'),
                                 d.pr.stage_switch_note(d, 'code_review'),
                                 retry=dict(binding=binding, reviewers=[]))
        d.require(token == d.recovery_context(), 'review inputs changed; repeat recovery review')
        record.pop('ce_artifacts', None)
        record.pop('patch_repair', None)
        record.pop('external_review', None)
        record['report'] = None
        record['fresh_ce_run'] = binding
        record['reason'] = 'fresh CE review in progress; supply a complete receipt or record-review-failure'
        d._archive_code_stop(record)
        return prompt + ('\nFresh review: do not reuse prior CE run artifacts. Capture a new recovery-context token now. '
                         'On another delivery failure use record-review-failure, not supply-review.')


def record_review_failure(d, token, wire):
    """Advance only the outstanding reviewer set; a failure never supplies a replacement."""
    with d.review_writer():
        record = ce_recovery(d, token)
        binding = record.get('fresh_ce_run') or record.get('ce_artifacts')
        d.require(binding and not record.get('patch_repair') and isinstance(wire, dict), 'fresh review required')
        meta = d.verified_review_patch_metadata()
        check_binding(d, meta, binding)
        # This command records only CE delivery progress, not a new aggregate review.
        # Never let optional fields in an Archon envelope erase peer evidence.
        normalized, retry = normalize_failure(wire, binding)
        d.require(retry, 'expected CE failure with valid missing reviewers; otherwise start a fresh review')
        failure = normalized['artifact_failure']
        prior = record.get('report') or {}
        # A delivery retry cannot adjudicate new restrictions. Reject mixed
        # envelopes before changing the token or archiving the prior report.
        allowed = {'blockers': [failure['failure_class']], 'missing_tasks': failure['missing_reviewers'],
                   'decisions': [], 'prerequisites': []}
        for field, delivery in allowed.items():
            values = wire.get(field)
            d.require(values is None or (isinstance(values, list) and all(
                item in delivery or item in prior.get(field, []) for item in values)),
                f'new {field} in delivery retry; obtain a fresh complete review')
        d.require(wire.get('external_review') is None or wire['external_review'] == prior.get('external_review'),
                  'changed peer evidence in delivery retry; obtain a fresh complete review')
        if 'fresh_ce_run' not in record:
            d.require(set(failure['missing_reviewers']) <= set(prior['artifact_failure']['missing_reviewers']),
                      'unexpected missing reviewers; fresh review required')
        record.pop('fresh_ce_run', None)
        old_ids = (prior.get('artifact_failure') or {}).get('missing_reviewers', [])
        other = [item for item in prior.get('missing_tasks', []) if item not in old_ids]
        current = {**prior, 'artifact_failure': failure, 'coverage_complete': False,
                   'missing_tasks': other + failure['missing_reviewers']}
        old_class = (prior.get('artifact_failure') or {}).get('failure_class')
        if old_class and isinstance(prior.get('blockers'), list):
            current['blockers'] = [failure['failure_class'] if b == old_class else b for b in prior['blockers']]
        if prior.get('status') == 'failed':
            current['reason'] = (wire.get('artifact_failure') or wire)['reason']
        record.update(ce_artifacts=binding, reason='review artifact failure: ' + failure['failure_class'],
                      report=current)
        if 'external_review' in current:
            record['external_review'] = current['external_review']
        d.require(token == d.recovery_context(), 'review inputs changed; repeat recovery review')
        d._archive_code_stop(record)
        return d.recovery_context()


def resume_review_artifacts(d, token):
    """Render a bounded CE retry, not a replacement receipt or an approval."""
    d.require(d.pending_review('code') and not d.file_for('replacement').exists(), 'no pending code artifact recovery')
    d.require(token == d.recovery_context(), 'review inputs changed; repeat recovery review')
    record = d.load('recovery')
    report = record.get('report')
    failure = report.get('artifact_failure') if isinstance(report, dict) else None
    binding = record.get('ce_artifacts')
    d.require(isinstance(binding, dict) and isinstance(failure, dict) and not record.get('patch_repair')
              and failure.get('failure_class') in ('artifact_write_denied', 'artifact_incomplete')
              and all(failure.get(k) == binding.get(k) for k in ('run_dir', 'scope_id')),
              'no matching CE artifact recovery; fresh review required')
    reviewers = failure.get('missing_reviewers')
    d.require(valid_missing_reviewers(reviewers), 'invalid missing reviewers; fresh review required')
    d.require(d.stage_adapter('code_review') == 'ce-code-review', 'CE review method changed')
    prompt = d._review_stage('code_review', d.stage('code_review'), d.pr.stage_switch_note(d, 'code_review'),
                             retry=dict(binding=binding, reviewers=reviewers))
    d.require(token == d.recovery_context(), 'review inputs changed; repeat recovery review')
    return prompt + (
        '\nRecover only the listed reviewers. Have CE revalidate retained artifacts against this same run, '
        'repository, base, head, scope, patch, untracked inputs, constraints, roster, reviewer ID, digest and '
        'model configuration; preserve valid results and provenance. Stop on '
        'mismatch or incomplete evidence. On another delivery failure pass the new CE failure JSON to '
        'record-review-failure with the current token. Otherwise return the complete merged report for '
        'supply-review, not just the delta.')
