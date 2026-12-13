# 盲審包裹 B：逾期催辦與升級

你是「金魚」審查員：你對這個專案一無所知，也不該知道。只根據下面的說明和程式碼判斷，不要猜測包裹外的東西。

## 這塊在做什麼（由設計者寫的需求）
同一個 AI 信箱伺服器。寄信時可以標「要對方動手」，這一塊負責算這封信什麼時候算逾期、誰欠誰回覆、整條回覆鏈有沒有解決，逾期了自動寄升級提醒給上一層，解決了就把提醒收掉。期望：不重複催、不漏催、已解決的不再催、背景迴圈不會卡死或狂寄。

## 請回答
1. 第一行寫 `判定：PASS` 或 `判定：FAIL`（有任何「嚴重」或「中」等級的洞就 FAIL）。
2. 一張洞表：| # | 等級（嚴重/中/小） | 位置（檔名:行號） | 問題（白話一句） | 會造成什麼後果 | 建議修法（一句） |
3. 只列你有把握、能在下面程式碼裡指出行號的問題；猜測的放最後「不確定」段，最多 3 條。
4. 不要評論風格、命名、註解語言。

## 程式碼

### server/server.py（第 1581–1860 行）
```
1581: def _due_at(hours, needs_action: bool, ask_opinion: bool) -> str:
1582:     if not hours:
1583:         return ""
1584:     try:
1585:         h = float(hours)
1586:     except (TypeError, ValueError):
1587:         raise ValueError("due_hours 要是數字（幾小時內回）")
1588:     if not (0 < h <= DUE_MAX_HOURS):
1589:         raise ValueError(f"due_hours 要在 0～{DUE_MAX_HOURS} 小時之間")
1590:     if not (needs_action or ask_opinion):
1591:         raise ValueError("期限只給要對方動手（needs_action）或徵求意見（ask_opinion）的信")
1592:     return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=h)).isoformat(timespec="seconds")
1593: 
1594: 
1595: def _due_label(due_at: str) -> str:
1596:     try:
1597:         return dt.datetime.fromisoformat(due_at).astimezone(LOCAL_TZ).strftime("%m/%d %H:%M")
1598:     except Exception:
1599:         return due_at
1600: 
1601: 
1602: def _check_chain(raw: str, frm: str, known: set, from_session: str = "") -> list:
1603:     """驗升級鏈：每層寫法同 to（身分要存在），不能是寄件人自己，不能重複，最多 ESCALATE_CHAIN_MAX 層。"""
1604:     chain = [x for x in _tos((raw or "").strip().lower()) if x] if (raw or "").strip() else []
1605:     if len(chain) > ESCALATE_CHAIN_MAX:
1606:         raise ValueError(f"escalate_to 最多 {ESCALATE_CHAIN_MAX} 層")
1607:     seen = set()
1608:     for esc in chain:
1609:         base, sub = _sub(esc)
1610:         if esc not in _recipients() and not (sub and base in known and LABEL_RE.match(sub)):
1611:             raise ValueError(f"escalate_to 每一層寫法跟 to 一樣，{esc!r} 不認得")
1612:         if _canon(base) == _canon(_sub(frm)[0]) and (not sub or sub == _label(from_session)):
1613:             raise ValueError("升級鏈不能有寄件人自己（含自己這一串）")
1614:         if _canon(esc) in seen:
1615:             raise ValueError(f"升級鏈重複：{esc}")
1616:         seen.add(_canon(esc))
1617:     return chain
1618: 
1619: 
1620: def _repliers(m: dict, items: list) -> set:
1621:     """回過這封的人（身分、身分:串名 兩種寫法都記）。不算：原寄件人自己的追問、伺服器代寄的升級信、撤回的回覆。"""
1622:     md = m.get("metadata") or {}
1623:     sender = _canon(_sub(md.get("from") or "")[0])
1624:     mine = lambda xm: _canon(_sub(xm.get("from") or "")[0]) == sender and (xm.get("from_session") or "") == (md.get("from_session") or "")
1625:     # 寄件人自己的追問（reply_to 原信）也算原信的延伸：收件人回追問也算回了原信
1626:     heads = {m.get("id")} | {x.get("id") for x in items if (x.get("metadata") or {}).get("reply_to") == m.get("id")
1627:                              and mine(x.get("metadata") or {}) and not (x.get("metadata") or {}).get("escalation_of")}
1628:     got = set()
1629:     for x in items:
1630:         xm = x.get("metadata") or {}
1631:         if xm.get("type") != "message" or xm.get("reply_to") not in heads or _recalled(x) or xm.get("escalation_of"):
1632:             continue
1633:         base = _canon(_sub(xm.get("from") or "")[0])
1634:         if mine(xm):
1635:             continue  # 同一串自己追問不算對方回了
1636:         got.add(base)
1637:         if xm.get("from_session"):
1638:             got.add(f"{base}:{xm['from_session']}")
1639:     return got
1640: 
1641: 
1642: def _owed(m: dict, items: list, active: set | None = None) -> list:
1643:     """還欠回覆的收件人：徵求意見＝還沒回的（含沒連線的，逾期就是要讓人看到誰失聯）；一般要動手的信＝收件人裡
1644:     還沒有 reply_to 回覆的那幾位（ACK 只是讀了，不算回）。寄給某一串（身分:串名）的要那一串回才算；寄給身分或群組的，
1645:     成員任何一串回都算（寄件人自己不算）。使用者不在這裡催。"""
1646:     md = m.get("metadata") or {}
1647:     op = _opinions(m, items, active)
1648:     if op is not None:  # 沒連線的只在「點名寄給他」時算欠（像失聯的對帳對象）；群組／all 裡沒連線的不擋
1649:         named = {_canon(x) for x in _tos(md.get("to")) if x not in _groups() and x != "all"}
1650:         off = {x for x in (op.get("offline") or []) if _canon(x) in named}
1651:         return sorted(x for x in set(op["pending"]) | off if _sub(x)[0] != "user")
1652:     got = _repliers(m, items)
1653:     sender = _canon(_sub(md.get("from") or "")[0])
1654:     return [t for t in _tos(md.get("to")) if _sub(t)[0] != "user" and not _answered_by(t, got, sender)]
1655: 
1656: 
1657: def _answered_by(addr: str, got: set, sender: str = "") -> bool:
1658:     """addr（身分、身分:串名、群組、all）那邊有沒有人在 got 裡回過：有串名只認那一串；群組／all 展開成員（扣寄件人）。"""
1659:     base, sub = _sub(addr)
1660:     if sub:
1661:         return f"{_canon(base)}:{sub}" in got
1662:     want = {_canon(_sub(n)[0]) for n in _members(addr)}
1663:     if len(want) > 1:
1664:         want -= {sender}
1665:     return bool(want & got)
1666: 
1667: 
1668: def _chain_resolved(m: dict, items: list) -> bool:
1669:     """已經升級過的層（例如代理、主控）代替原收件人回了原信，就算解決。"""
1670:     md = m.get("metadata") or {}
1671:     level = int(md.get("escalate_level") or 0)
1672:     if not level:
1673:         return False
1674:     got = _repliers(m, items)
1675:     sender = _canon(_sub(md.get("from") or "")[0])
1676:     return any(_answered_by(x, got, sender) for x in _chain(md)[:level])
1677: 
1678: 
1679: def _overdue(m: dict, items: list, now=None, active: set | None = None) -> dict | None:
1680:     md = m.get("metadata") or {}
1681:     due = md.get("due_at")
1682:     if not due or md.get("type") != "message" or _closed(m):
1683:         return None
1684:     try:
1685:         d = dt.datetime.fromisoformat(due)
1686:     except ValueError:
1687:         return None
1688:     now = now or dt.datetime.now(dt.timezone.utc)
1689:     if now < d:
1690:         return None
1691:     owed = _owed(m, items, active)
1692:     if not owed or _chain_resolved(m, items):
1693:         return None
1694:     out = {"due_at": due, "late_hours": round((now - d).total_seconds() / 3600, 1), "owed": owed}
1695:     if md.get("escalated_at"):
1696:         out["escalated"] = {"at": md.get("escalated_at"), "id": md.get("escalated_id") or "",
1697:                             "to": md.get("escalated_to") or "", "level": int(md.get("escalate_level") or 1)}
1698:     return out
1699: 
1700: 
1701: @mcp.tool()
1702: def message_overdue(session: str = "", everyone: bool = False) -> list:
1703:     """列出你寄出、有設 due_hours、已過期還有人沒回的留言（誰還欠、晚了幾小時、升級過沒）。
1704:     everyone=true 列全桌的逾期信（看誰失聯、卡在哪）。Claude 的對話串帶 session=串名只看本串寄的。
1705:     對方回了或你結案就不再列；要放棄等待就 message_close 寫原因。"""
1706:     me = _canon(current_agent.get())
1707:     label = _label(session)
1708:     items = _list_all()
1709:     active = _active(items)
1710:     now = dt.datetime.now(dt.timezone.utc)
1711:     out = []
1712:     for m in items:
1713:         md = m.get("metadata") or {}
1714:         if not md.get("due_at") or md.get("type") != "message" or _is_test(m):
1715:             continue
1716:         if not everyone:
1717:             if _canon(_sub(md.get("from") or "")[0]) != me:
1718:                 continue
1719:             if label and (md.get("from_session") or "") != label:
1720:                 continue
1721:         od = _overdue(m, items, now, active)
1722:         if od:
1723:             out.append({"id": m.get("id"), "from": md.get("from"), "from_session": md.get("from_session") or "",
1724:                         "to": md.get("to"), "subject": md.get("subject"), "project": md.get("project"), **od})
1725:     out.sort(key=lambda x: -x["late_hours"])
1726:     return out
1727: 
1728: 
1729: def _project_chain(project: str) -> list:
1730:     """專案卡上設定的升級鏈（負責串 → 代理裁決人 → 主控 → 使用者）。專案卡還沒有這些欄位時回空，改用 ESCALATE_TO。
1731:     欄位由「去主控集中化」那一包定；這裡只讀 status metadata 的 escalate_chain（逗號分隔，寫法同 to）。"""
1732:     try:
1733:         st = [m for m in _list_all() if (m.get("metadata") or {}).get("type") == "status"
1734:               and (m.get("metadata") or {}).get("project") == project]
1735:     except Exception:
1736:         return []
1737:     raw = ((st[-1].get("metadata") or {}).get("escalate_chain") or "") if st else ""
1738:     return [x for x in _tos(raw.lower()) if x][:ESCALATE_CHAIN_MAX] if raw.strip() else []
1739: 
1740: 
1741: def _chain(md: dict) -> list:
1742:     if md.get("escalate_to"):
1743:         return _tos(md["escalate_to"])
1744:     return _project_chain(md.get("project") or "") or ([x for x in _tos(ESCALATE_TO) if x][:ESCALATE_CHAIN_MAX] if ESCALATE_TO else [])
1745: 
1746: 
1747: def _escalate_overdue(now=None) -> list:
1748:     """掃一輪：逾期還有人沒回的信，照升級鏈往下寄一層（第 k 層在過期後 (k-1)×期限長度 才寄），以原寄件人名義寄一封彙整
1749:     （reply_to 原信、needs_action），寫回 escalate_level／escalated_at／escalated_id／escalated_to。
1750:     寄不出去（例如對象就是寄件人自己）也記下、算過這一層，不重試。回這輪處理的原信編號。"""
1751:     now = now or dt.datetime.now(dt.timezone.utc)
1752:     items = _list_all()
1753:     active = _active(items)
1754:     done = []
1755:     for m in items:
1756:         md = m.get("metadata") or {}
1757:         if not md.get("due_at") or _is_test(m):
1758:             continue
1759:         od = _overdue(m, items, now, active)
1760:         if not od:
1761:             if md.get("escalated_at") and not md.get("escalation_done"):
1762:                 _close_escalations(m, items)  # 原信解決或結案了：升級信跟著收掉，不留在別人的待辦
1763:             continue
1764:         chain = _chain(md)
1765:         level = int(md.get("escalate_level") or (1 if md.get("escalated_at") else 0))
1766:         if level >= len(chain):
1767:             continue
1768:         try:
1769:             step = dt.timedelta(hours=float(md.get("due_hours") or 0))
1770:         except ValueError:
1771:             step = dt.timedelta(0)
1772:         if now < dt.datetime.fromisoformat(od["due_at"]) + step * level:
1773:             continue
1774:         target = chain[level]
1775:         subj = f"逾期沒回（第 {level + 1} 層）：{(md.get('subject') or '')[:36]}"
1776:         # 大象金魚：升級信要讓沒看過前情的人（金魚）也看得懂，原信主旨、內文摘錄、誰欠、晚多久、能做什麼都寫在信裡
1777:         orig = (md.get("body") or "").strip()
1778:         body = (f"原信：{md.get('subject') or ''}\n"
1779:                 + (f"原信內文摘錄：{orig[:ESCALATE_EXCERPT]}{'…' if len(orig) > ESCALATE_EXCERPT else ''}\n" if orig else "")
1780:                 + (f"原信附檔／路徑：{md.get('ref')}\n" if md.get("ref") else "")
1781:                 + f"寄件：{md.get('from')}{':' + md['from_session'] if md.get('from_session') else ''} → {md.get('to')}"
1782:                 f"（{'徵求意見' if md.get('ask_opinion') == 'yes' else '要動手'}，原信編號 {m.get('id')}）\n"
1783:                 f"期限 {_due_label(od['due_at'])}，已晚 {od['late_hours']} 小時；還沒回：{'、'.join(od['owed'])}。\n"
1784:                 + (f"之前已升級給：{'、'.join(chain[:level])}，都還沒解決。\n" if level else "")
1785:                 + "你可以：直接替他們回原信（reply_to 原信編號，回了就算解決、不再往下升級）、催原收件人、或請寄件人 message_close 放棄等待。"
1786:                 "這封由伺服器自動寄出，每層只寄一次。")
1787:         if len(body) > 1000:
1788:             body = body[:997] + "…"
1789:         with _write_lock:  # 寄之前在鎖內重讀：寄件人剛結案或別的進程已升級過這層就不寄
1790:             try:
1791:                 cur = _find_message(m.get("id"))
1792:             except ValueError:
1793:                 continue
1794:             cmd = cur.get("metadata") or {}
1795:             if _closed(cur) or int(cmd.get("escalate_level") or (1 if cmd.get("escalated_at") else 0)) != level:
1796:                 continue
1797:         sent_id, err = "", ""
1798:         try:
1799:             if _canon(target) == _canon(_sub(md.get("from") or "")[0]):
1800:                 raise ValueError("升級對象就是寄件人自己")
1801:             res = _send(md.get("from"), target, subj, body, True, md.get("project") or "general", "",
1802:                         reply_to=m.get("id"), from_session=md.get("from_session") or "overdue-escalate",
1803:                         extra={"escalation_of": m.get("id")})
1804:             sent_id = next((r.get("id") for r in _items(res) if r.get("id")), "")
1805:         except Exception as e:
1806:             err = str(e)[:120]
1807:         try:
1808:             with _write_lock:
1809:                 cur = _find_message(m.get("id"))
1810:                 nmd = dict(cur.get("metadata") or {})
1811:                 if not nmd.get("escalate_to"):  # 第一次升級時把當下的鏈固定在信上，之後改專案卡或環境變數不會錯位
1812:                     nmd["escalate_to"] = ",".join(chain)
1813:                 nmd["escalation_done"] = ""  # 結案又取消後再升級：之後解決時要重新收這批升級信
1814:                 nmd.update(escalate_level=str(level + 1), escalated_at=now.isoformat(timespec="seconds"), escalated_id=sent_id,
1815:                            escalated_to=target if not err else f"{target}（寄不出：{err}）")
1816:                 _st_update(m.get("id"), cur.get("memory") or "", nmd)
1817:         except Exception as e:  # 寄出了卻沒記下：下一輪可能重寄同一層，至少留紀錄
1818:             print(f"[逾期升級] {m.get('id')} 第 {level + 1} 層已寄 {sent_id or '（沒寄出）'} 但寫回失敗：{e}", flush=True)
1819:             continue
1820:         done.append(m.get("id"))
1821:     return done
1822: 
1823: 
1824: def _close_escalations(m: dict, items: list) -> None:
1825:     """原信不再逾期（有人回了或結案）：把伺服器代寄、還開著的升級信以原寄件人名義結案，原信記 escalation_done。"""
1826:     md = m.get("metadata") or {}
1827:     by = md.get("from") + (f":{md['from_session']}" if md.get("from_session") else "")
1828:     ok = True
1829:     for x in items:
1830:         xm = x.get("metadata") or {}
1831:         if xm.get("escalation_of") == m.get("id") and not _closed(x):
1832:             try:
1833:                 _close(by, x.get("id"), "原信已有人回覆或已結案，這封升級信自動收掉")
1834:             except Exception as e:
1835:                 ok = False
1836:                 print(f"[逾期升級] 收掉升級信 {x.get('id')} 失敗：{e}", flush=True)
1837:     if not ok:
1838:         return  # 有一封沒收掉：先不記 escalation_done，下一輪再試
1839:     try:
1840:         with _write_lock:
1841:             cur = _find_message(m.get("id"))
1842:             nmd = dict(cur.get("metadata") or {})
1843:             nmd["escalation_done"] = _now_tw()
1844:             _st_update(m.get("id"), cur.get("memory") or "", nmd)
1845:     except Exception as e:
1846:         print(f"[逾期升級] {m.get('id')} 記 escalation_done 失敗：{e}", flush=True)
1847: 
1848: 
1849: def _escalate_loop() -> None:
1850:     while True:
1851:         time.sleep(ESCALATE_MINUTES * 60)
1852:         try:
1853:             n = _escalate_overdue()
1854:             if n:
1855:                 print(f"[逾期升級] 這輪寄出 {len(n)} 封", flush=True)
1856:         except Exception as e:
1857:             print(f"[逾期升級] 這輪失敗：{e}", flush=True)
1858: 
1859: 
1860: @mcp.tool(meta={"anthropic/alwaysLoad": True})
```
