"""Read direct message relationships from the local coordination database."""

from collections import defaultdict


def find_direct(conn, session, ref):
    """Look up an exact ID or unambiguous displayed prefix in one session's mail."""
    row = conn.execute(
        "SELECT id, from_sid, to_sid FROM messages WHERE id = ? AND to_sid != '*' "
        "AND (to_sid = ? OR from_sid = ?)", (ref, session, session)).fetchone()
    if row:
        return row
    if len(ref) >= 8:
        # Deliberately no LIKE: underscores and percent signs are literal.
        rows = conn.execute(
            "SELECT id, from_sid, to_sid FROM messages WHERE substr(id, 1, ?) = ? "
            "AND to_sid != '*' AND (to_sid = ? OR from_sid = ?) LIMIT 2",
            (len(ref), ref, session, session)).fetchall()
        if len(rows) == 1:
            return rows[0]
        if rows:
            raise ValueError("ambiguous message prefix, use the full message ID")
    raise ValueError("no matching direct message for this session")


def unread_direct(conn, session, cutoff, request=None):
    """Return one unread ID without selecting a body or touching receipts."""
    sql = ("SELECT m.id FROM messages m LEFT JOIN msg_receipts r "
           "ON r.msg_id=m.id AND r.session_id=m.to_sid WHERE m.to_sid=? "
           "AND m.created_at>? AND COALESCE(r.read_at,'')=''")
    args = [session, cutoff]
    if request:
        mid, _, peer = request
        # A legacy eight-character reference must still be unambiguous.
        try:
            short = mid[:8] if find_direct(conn, session, mid[:8])[0] == mid else mid
        except ValueError:
            short = mid
        sql += " AND m.from_sid=? AND m.reply_to IN (?,?)"
        args.extend([peer, mid, short])
    row = conn.execute(sql + " ORDER BY m.created_at, m.rowid LIMIT 1", args).fetchone()
    return row[0] if row else None


def thread(conn, session, ref, limit):
    """Return the newest part of the connected thread, in chronological order.

    A peer controls reply_to. Never traverse into a different pair or a broadcast.
    Older senders copied the eight-character IDs displayed by 'msg read'.
    """
    if not 1 <= limit <= 500:
        raise ValueError("thread limit must be between 1 and 500")
    seed, a, b = find_direct(conn, session, ref)
    parents = dict(conn.execute(
        "SELECT id, reply_to FROM messages WHERE (from_sid=? AND to_sid=?) "
        "OR (from_sid=? AND to_sid=?) ORDER BY created_at, rowid", (a, b, b, a)))
    prefixes = {}
    for mid in parents:
        prefix = mid[:8]
        prefixes[prefix] = mid if prefix not in prefixes else None
    links = defaultdict(list)
    for mid, parent in parents.items():
        if parent not in parents:
            parent = prefixes.get(parent)
        if parent:
            links[mid].append(parent)
            links[parent].append(mid)
    seen, pending = set(), [seed]
    while pending:
        mid = pending.pop()
        if mid not in seen:
            seen.add(mid)
            pending.extend(links[mid])
    ids = [mid for mid in parents if mid in seen][-limit:]
    placeholders = ",".join("?" for _ in ids)
    # Pull bodies only for this page. Receipts refer to the recipient on this
    # device. A bus acceptance alone never means the peer read the message.
    results = conn.execute(
        "SELECT m.id, m.from_sid, m.to_sid, m.created_at, m.body, m.reply_to, "
        "b.entry_id AS bus_entry_id, r.delivered_at, r.read_at, r.boundary "
        "FROM messages m LEFT JOIN msg_bus_entries b ON b.msg_id=m.id "
        "LEFT JOIN msg_receipts r ON r.msg_id=m.id AND r.session_id=m.to_sid "
        f"WHERE m.id IN ({placeholders}) ORDER BY m.created_at, m.rowid", ids)
    keys = [col[0] for col in results.description]
    rows = [dict(zip(keys, row)) for row in results]
    for msg in rows:
        msg["state"] = ("read" if msg["read_at"] else
                        "notified" if msg["delivered_at"] else "unconfirmed")
    return rows
