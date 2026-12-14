"""Current cross-scan closure eligibility. Historical finding rows stay immutable."""

# Alias tj. Match the metadata written only after JobManager completes coverage checks.
COMPLETED_JOB_SQL = """
    (tj.deleted_at IS NULL AND tj.status='completed' AND tj.coverage_status='complete'
     AND julianday(tj.finished_at) IS NOT NULL
     AND ((tj.mode='full' AND tj.completion_kind IN ('full','full_reconcile'))
          OR (tj.mode='incremental' AND tj.completion_kind='incremental')))
"""


def _signed(field: str) -> str:
    # Legacy history may be blank or malformed. It cannot establish a closure.
    return ("json_extract(CASE WHEN json_valid(h.evidence_json) THEN h.evidence_json END,"
            f"'$.verified_after[0].{field}')")


# Alias f. Use the append-only signoff history as the event, not an unverified
# task flag. A reopened task, superseded check, or deleted scan no longer masks
# its original finding. A different attachment or newer recurrence never matches.
UNSIGNED_SPECIALIST_SQL = f"""
    ((f.rule_code NOT LIKE 'ATT-%' AND f.rule_code NOT LIKE 'PDF-%') OR NOT EXISTS (
        SELECT 1 FROM rectification_tasks r
        JOIN rectification_status_history h ON h.task_id=r.id AND h.to_status='signoff'
            AND h.from_status='passed' AND h.created_at=r.closed_at AND TRIM(h.actor)<>''
        JOIN scan_jobs tj ON tj.id={_signed('job_id')}
        JOIN document_snapshots s ON s.id={_signed('snapshot_id')}
            AND s.job_id=tj.id AND s.document_id=r.document_id
        JOIN m3_scoped_checks mc ON mc.job_id=tj.id AND mc.document_id=r.document_id
            AND mc.object_key={_signed('object_key')} AND mc.snapshot_id=s.id
        WHERE r.finding_id=f.id AND r.document_id=f.document_id AND r.rule_code=f.rule_code
          AND r.status='signoff' AND {_signed('task_id')}=r.id AND {_signed('finding_id')}=f.id
          AND {_signed('document_id')}=f.document_id AND {_signed('rule_code')}=f.rule_code
          AND {_signed('rule_version')}=f.rule_version AND {_signed('site_scope')}=f.site_scope
          AND {COMPLETED_JOB_SQL} AND tj.id>f.job_id AND s.source_snapshot_id IS NULL
          AND s.captured_at={_signed('captured_at')} AND mc.captured_at=s.captured_at
          AND mc.snapshot_hash={_signed('snapshot_sha256')} AND mc.status='ok'
          AND mc.content_hash={_signed('content_sha256')} AND mc.checked_at={_signed('checked_at')}
          AND EXISTS (SELECT 1 FROM json_each(
              CASE WHEN json_valid(mc.rule_codes_json) THEN mc.rule_codes_json END
          ) AS codes WHERE codes.value=f.rule_code)
          AND ((f.rule_code LIKE 'ATT-%' AND mc.object_key LIKE 'att:%'
                AND f.stable_key=f.document_id||':'||f.rule_code||':'||mc.object_key)
            OR (f.rule_code LIKE 'PDF-%' AND mc.object_key='pdf'
                AND f.stable_key=f.document_id||':'||f.rule_code))
    ))
"""
