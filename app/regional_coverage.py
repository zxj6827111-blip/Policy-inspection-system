"""Per-task regional selection boundary and fail-closed evidence projection.

The selection is committed *before* detail I/O. An interrupted link pass has
a named location, not an implicit successful result. Never backfill old jobs.
"""
from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
import json

from app.db import utc_now
from app.domain import SafetyPause

# 淮安/宿迁的列表按发布时间排序且同页顺序会漂移：续检必须按稳定身份而不是页码位置。
# 任务里保存契约字符串，旧版位置续检任务（缺少该契约）不得再恢复。
REGIONAL_QUERY_CONTRACT = "regional-snapshot-continuous-v1"


def _digest(value):
    return sha256(value.encode()).hexdigest()


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


def _position(job_id, target, item):
    return job_id, target.key, item.page_number, item.item_index


def _identity(item):
    return item.stable_id or item.url or f"position:{item.page_number}:{item.item_index}"


def select(db, job_id, target, item):
    identity = _identity(item)
    digest = _digest(_dump([item.url, item.title, item.published_date, item.source_channel_id,
                            item.doc_flag, item.content_fingerprint, item.api_record_id]))
    shift = None
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        prior = c.execute(
            "SELECT * FROM regional_selections WHERE job_id=? AND target_key=? AND identity=?",
            (job_id, target.key, identity),
        ).fetchone()
        if prior:
            if prior["list_digest"] != digest:
                raise SafetyPause("续检时目录对象内容已变化，旧证据保留，请另建批次")
            old = (int(prior["page_number"]), int(prior["item_index"]))
            if old != (int(item.page_number), int(item.item_index)):
                c.execute(
                    """UPDATE regional_selections SET page_number=?,item_index=?
                    WHERE job_id=? AND target_key=? AND identity=?""",
                    (item.page_number, item.item_index, job_id, target.key, identity),
                )
                shift = old
        else:
            c.execute("""INSERT INTO regional_selections(job_id,target_key,page_number,item_index,source_label,
                identity,list_digest,title,url,selected_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (*_position(job_id, target, item), target.label, identity, digest, item.title, item.url, utc_now()))
    if shift is not None:
        # 目录位移只记账，不阻断续检；同一身份仍复用同一份已选证据。
        db.add_job_event(
            job_id, "selection_reanchored",
            f"{target.label} 列表位移：{identity} 由第 {shift[0]} 页第 {shift[1] + 1} 条"
            f"移至第 {item.page_number} 页第 {item.item_index + 1} 条，已按身份重新锚定",
            item.url, target_key=target.key, identity=identity,
            old_page=shift[0], old_item_index=shift[1],
            new_page=int(item.page_number), new_item_index=int(item.item_index),
        )


def guard_snapshot(db, job_id, target, item, record):
    digest = _digest(json.dumps(record.snapshot_payload(), ensure_ascii=False, default=str))
    with db.connect() as c:
        prior = c.execute(
            """SELECT snapshot_hash FROM regional_selections
            WHERE job_id=? AND target_key=? AND identity=?""",
            (job_id, target.key, _identity(item)),
        ).fetchone()
        if prior and prior[0] and prior[0] != digest:
            raise SafetyPause("续检时原件快照已变化，不能拼接新旧证据，请另建批次")


def mark_open(db, job_id, target, item, document_id):
    with db.connect() as c:
        raw = c.execute("SELECT raw_json FROM document_snapshots WHERE job_id=? AND document_id=?",
                        (job_id, document_id)).fetchone()[0]
        c.execute("""UPDATE regional_selections SET document_id=?,snapshot_hash=?,page_number=?,item_index=?
            WHERE job_id=? AND target_key=? AND identity=?""",
            (document_id, _digest(raw), item.page_number, item.item_index,
             job_id, target.key, _identity(item)))


def _transport(row):
    return _digest(_dump({k:row[k] for k in ("link_kind","original_url","final_url","status_code","result",
        "error_type","page_title","redirect_chain_json","source_area","link_text","source_page_url",
        "interaction_type","visible","review_status","evidence")}))


def save_receipt(conn, job_id, document_id, link_id, index, proof):
    row = conn.execute("SELECT * FROM link_checks WHERE id=? AND job_id=? AND document_id=?",
                       (link_id,job_id,document_id)).fetchone()
    raw = conn.execute("SELECT raw_json FROM document_snapshots WHERE job_id=? AND document_id=?",
                       (job_id,document_id)).fetchone()[0]
    digest = _digest(raw)
    content = {k:str(proof.get(k) or "") for k in ("status","evidence","advice","content_hash")}
    # No raw PDF/Office or remote markup in storage. Seal only the narrowly attested text digest.
    if proof.get("body_text"):
        content["main_text_sha256"] = _digest(proof["body_text"])
    envelope = _dump(dict(job=job_id, document=document_id, snapshot=digest, anchor=index,
                          transport=_transport(row), content=content))
    conn.execute("""INSERT INTO regional_link_receipts VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(job_id,document_id,snapshot_hash,anchor_index) DO UPDATE SET
        link_id=excluded.link_id,receipt_json=excluded.receipt_json,digest=excluded.digest""",
        (job_id,document_id,digest,index,link_id,envelope,_digest(envelope)))


def receipts(conn, job_id, document_id=None):
    out = {}
    for row in conn.execute("""SELECT r.*,l.*,ds.raw_json FROM regional_link_receipts r
        JOIN link_checks l ON r.link_id=l.id AND l.job_id=r.job_id AND l.document_id=r.document_id
        JOIN document_snapshots ds ON ds.job_id=r.job_id AND ds.document_id=r.document_id
        WHERE r.job_id=? AND (? IS NULL OR r.document_id=?)""", (job_id,document_id,document_id)):
        raw = row["receipt_json"]
        if _digest(raw) != row["digest"] or _digest(row["raw_json"]) != row["snapshot_hash"]:
            continue
        try:
            proof = json.loads(raw)
            anchor = json.loads(row["raw_json"])["related_links"][row["anchor_index"]]
            if any(anchor.get(k) != row[col] for k,col in (
                ("url","original_url"),("kind","link_kind"),("source_area","source_area"),
                ("source_page_url","source_page_url"),("link_text","link_text"),("visible","visible")
            )):
                continue
            if (proof["job"],proof["document"],proof["snapshot"],proof["anchor"],proof["transport"]) != (
                    job_id,row["document_id"],row["snapshot_hash"],row["anchor_index"],_transport(row)):
                continue
            content = proof["content"]
            if not isinstance(content, dict):
                continue
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            continue
        out[(row["document_id"],row["anchor_index"])] = content
    return out


def completed_receipts(db, job_id, document_id):
    with db.connect() as c:
        return {idx for (doc,idx) in receipts(c, job_id, document_id)}


def selections(conn, job_id):
    values = []
    for r in conn.execute("""SELECT s.*,i.detail_status,
        COALESCE(i.document_id,i.reused_document_id) AS archived_id,i.reason,
        d.raw_json
        FROM regional_selections s LEFT JOIN scan_item_results i ON i.id=(
            SELECT x.id FROM scan_item_results x
            WHERE x.job_id=s.job_id AND x.target_key=s.target_key AND x.url=s.url
            ORDER BY x.id DESC LIMIT 1)
        LEFT JOIN document_snapshots d ON d.job_id=s.job_id AND
        d.document_id=COALESCE(i.document_id,i.reused_document_id)
        WHERE s.job_id=? ORDER BY s.target_key,s.page_number,s.item_index,s.identity""", (job_id,)):
        row = dict(r)
        raw = row.pop("raw_json")
        row["captured"] = bool(raw and row["snapshot_hash"] and _digest(raw) == row["snapshot_hash"]
                               and row["document_id"] == row["archived_id"])
        values.append(row)
    return values


def status(sel):
    if sel["detail_status"] == "out_of_scope":
        return "范围外（上级来源）"
    if sel["detail_status"] == "exception":
        return "详情未归档"
    if sel["archived_id"] and not sel["captured"]:
        return "快照不足或变化"
    if not sel["archived_id"] or not sel["captured"]:
        return "关联检查中断或未完成" if sel["document_id"] else "已选未完成"
    return "已归档（复用）" if sel["detail_status"].startswith("reused") else "已归档"


def summaries(selected, checks, targets):
    groups = defaultdict(list)
    for row in selected:
        groups[row["source_label"]].append(row)
    files = defaultdict(dict)
    for row in checks:
        identity = (row["document_id"], row["snapshot_sha256"])
        if not identity[0]:
            continue
        bucket = files[row["source_site"]].setdefault(identity, set())
        code = row["rule_code"]
        if code == "JS-BODY" and row["status"] == "正文可读":
            bucket.add("read")
        if (row["status"] in ("未判定", "待核") or
                (code == "JS-COVERAGE" and "未判定" in row["evidence"])):
            bucket.add("open")
    links = defaultdict(list)
    for row in targets:
        links[row["source_site"]].append(row)
    result = {}
    for source in sorted(groups.keys() | files.keys() | links.keys()):
        group, docs = groups[source], files[source]
        archived = [s for s in group if status(s).startswith("已归档")]
        out_of_scope = [s for s in group if status(s).startswith("范围外")]
        missing = sum("read" not in fields for fields in docs.values())
        undecided = sum("open" in fields for fields in docs.values())
        attachments = sum(r["label"] == "附件" and r["content_status"] != "已核对" for r in links[source])
        primary = len({r["document_id"] for r in links[source] if r.get("main_verified")})
        interpretations = sum(r["label"] == "政策解读" and r["content_status"] != "已核对" for r in links[source])
        absent = sum(r["status"] == "未执行" for r in links[source])
        count = len(group) - len(archived) - len(out_of_scope) if group else None
        reasons = sorted({status(s) for s in group if not status(s).startswith(("已归档", "范围外"))})
        why = "、".join(f"{key} {sum(status(s)==key for s in group)} 件" for key in reasons)
        selection = (f"本轮选样 {len(group)} 件，已归档 {len(archived)} 件（复用 "
                     f"{sum('复用' in status(s) for s in group)} 件），范围外（上级来源，不纳入本级核验） "
                     f"{len(out_of_scope)} 件，本轮未归档 {count} 件" + (f"（{why}）" if why else "")
                     if group else "本轮选样及未归档数不可还原")
        summary = (f"{selection}；正文未读或缺证 {missing} 件；关键字段未核 {undecided} 件；"
                   f"主附件要素已核 {primary} 件；附件待取证 {attachments} 项；解读未核 {interpretations} 项；关联未执行 {absent} 项")
        if any("复用" in status(s) for s in group):
            summary += "；复用件关联见原栏目，不重复计入本栏"
        result[source] = dict(source=source, selected=len(group) if group else None, archived=len(archived) if group else None,
                              unarchived=count, body_pending=missing, field_pending=undecided,
                              attachment_pending=attachments, main_verified=primary, interpretation_pending=interpretations,
                              absent=absent, summary=summary,
                              pending=bool(not group or count or missing or undecided or attachments or interpretations or absent))
    return result
