# 盲審包裹 D：進度卡、認領與寫記憶

你是「金魚」審查員：你對這個專案一無所知，也不該知道。只根據下面的說明和程式碼判斷，不要猜測包裹外的東西。

## 這塊在做什麼（由設計者寫的需求）
同一個 AI 共用伺服器。每個專案有一張「進度卡」（白板卡），AI 更新時要帶上次讀到的版本號防止互相覆蓋；「認領」是宣告「我正在動某台機器」避免兩個 AI 同時改同一台；memory_add 是寫一筆決策或筆記。期望：版本衝突時不會默默蓋掉別人的、過期認領能被接手、重送同一筆不會存兩筆。

## 請回答
1. 第一行寫 `判定：PASS` 或 `判定：FAIL`（有任何「嚴重」或「中」等級的洞就 FAIL）。
2. 一張洞表：| # | 等級（嚴重/中/小） | 位置（檔名:行號） | 問題（白話一句） | 會造成什麼後果 | 建議修法（一句） |
3. 只列你有把握、能在下面程式碼裡指出行號的問題；猜測的放最後「不確定」段，最多 3 條。
4. 不要評論風格、命名、註解語言。

## 程式碼

### server/server.py（第 599–910 行）
```
599: def _ts(ts):
600:     """ISO 時間字串轉成帶時區的 datetime；讀不出回 None。"""
601:     try:
602:         d = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
603:         return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
604:     except Exception:
605:         return None
606: 
607: 
608: FLIP_SLACK_S = 120  # 切開關時 updated_at 會比 pingpong_at／priority_at 晚一點點，兩分鐘內都算同一次
609: 
610: 
611: def _status_when(m: dict):
612:     """進度卡真正的最後更新時間（切乒乓、優先序不算）。status_at 是第一次切開關前的時間。
613:     線上 Mem0 的更新會合併舊 metadata，10/21 前的 project_set_status 刪不掉 status_at，
614:     所以最後寫入比最後一次切開關晚兩分鐘以上，就表示之後又改過內容，用最後寫入時間（舊資料不用改）。"""
615:     md = m.get("metadata") or {}
616:     last = m.get("updated_at") or m.get("created_at")
617:     if not md.get("status_at"):
618:         return last
619:     flips = [x for x in (_ts(md.get("pingpong_at")), _ts(md.get("priority_at"))) if x]
620:     u = _ts(last)
621:     if u and flips and (u - max(flips)).total_seconds() > FLIP_SLACK_S:
622:         return last
623:     return md["status_at"]
624: 
625: 
626: def _age_hours(m: dict) -> float:
627:     ts = m.get("updated_at") or m.get("created_at")
628:     try:
629:         d = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
630:         if d.tzinfo is None:
631:             d = d.replace(tzinfo=dt.timezone.utc)
632:         return (dt.datetime.now(dt.timezone.utc) - d).total_seconds() / 3600
633:     except Exception:
634:         return 0.0  # 讀不出時間就當作新的（寧可擋住，不要誤放）
635: 
636: 
637: def _version(text: str) -> str:
638:     return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:12]
639: 
640: 
641: def _claims(t: str) -> list:
642:     """同一個 target 的所有 claim，不分專案（同一台機器掛在哪個專案下被認領都算）。"""
643:     return [m for m in _list_all()
644:             if _match(m, type="claim") and _norm((m.get("metadata") or {}).get("target")) == _norm(t)]
645: 
646: 
647: def _clean(s: str, name: str, limit: int = 1000) -> str:
648:     s = (s or "").strip()
649:     if not s:
650:         raise ValueError(f"{name} 不可為空")
651:     if len(s) > limit:
652:         raise ValueError(f"{name} 太長（上限 {limit} 字）")
653:     return s
654: 
655: 
656: def _body(s: str, name: str, limit: int = 1000) -> str:
657:     """內文：去掉開頭自帶的 [狀態]／[筆記] 等標籤（工具會自己加），避免重複或冒充別種記憶。"""
658:     return _clean(TAG_RE.sub("", _clean(s, name, limit)), name, limit)
659: 
660: 
661: FOOT_RE = re.compile(r"^\d{4}-\d{2}-\d{2} 使用者補充：")  # 使用者在公告欄加的註腳，一行一條接在原文最後；只有伺服器能寫
662: FOOT_ONE_MAX = 500     # 一條註腳最多幾字
663: FOOT_TOTAL_MAX = 1000  # 一筆記憶的註腳加起來最多幾字（另外算，不佔原文的 1000 字）
664: 
665: 
666: def _foot_split(text: str) -> tuple:
667:     """把最後面連續的註腳行分出來：回傳（原文, [註腳行]）。"""
668:     lines = (text or "").rstrip().split("\n")
669:     i = len(lines)
670:     while i > 1 and FOOT_RE.match(lines[i - 1].strip()):  # 第一行一定是原文
671:         i -= 1
672:     return "\n".join(lines[:i]).rstrip(), [x.strip() for x in lines[i:]]
673: 
674: 
675: def _foot_strip(content: str) -> str:
676:     """AI 送來的內文：拿掉所有長得像註腳的行（註腳由伺服器保管，AI 不能新增、改寫或冒充使用者）。"""
677:     return "\n".join(x for x in (content or "").split("\n") if not FOOT_RE.match(x.strip()))
678: 
679: 
680: _feet_carry = contextvars.ContextVar("feet_carry", default=())  # 審核合併時，被併掉那幾筆的註腳要接到合併後那筆
681: 
682: 
683: def _proj(p: str) -> str:
684:     p = _clean(p, "project", 60).lower()
685:     if not PROJECT_RE.match(p):
686:         raise ValueError(f"project 只能用小寫英文、數字與 - _ .（例如 mem0、homelab-network），收到 {p!r}")
687:     return p
688: 
689: 
690: # 白板專案卡的「乒乓」開關，存在 status 記憶的 metadata；pingpong_flips 是切過幾次（白板「更新幾次」要扣掉）
691: PINGPONG_KEYS = ("pingpong", "pingpong_by", "pingpong_at", "pingpong_flips")
692: 
693: 
694: def _pingpong(md: dict) -> bool:
695:     """這個專案有沒有打開乒乓（使用者在公告欄白板右鍵切換）；沒設過就是關。"""
696:     return str(md.get("pingpong") or "").lower() in ("yes", "true", "1")
697: 
698: 
699: # 白板專案卡的優先序：1 最優先…4，5＝暫停；也存在 status 記憶的 metadata。
700: # 清除時寫空字串（不刪鍵）；priority_flips 是改過幾次，白板「更新幾次」跟乒乓開關一樣要扣掉。
701: PRIORITY_KEYS = ("priority", "priority_by", "priority_at", "priority_flips")
702: PAUSED = 5
703: 
704: 
705: def _priority(md: dict) -> int:
706:     """專案卡的優先序 1～5；沒設（或看不懂）回 0。"""
707:     v = str(md.get("priority") or "").strip()
708:     return int(v) if v in ("1", "2", "3", "4", "5") else 0
709: 
710: 
711: def _write_readback(memory_id: str, text: str, metadata: dict, agent_id=None) -> dict:
712:     """按完整 ID 直接讀儲存層；結果未知時不重寫、不猜 ID、不帶出他筆內容。"""
713:     out = {"verified": False, "id": memory_id or None,
714:            "checked_at": dt.datetime.now(dt.timezone.utc).isoformat()}
715:     if not memory_id:
716:         return dict(out, reason="missing_id", retry_write=False)
717:     try:
718:         row = STORE.get(memory_id)
719:     except Exception:
720:         return dict(out, reason="lookup_failed", retry_write=False)
721:     if row is None:
722:         return dict(out, reason="not_found", retry_write=False)
723:     if not isinstance(row, dict) or not isinstance(row.get("metadata"), dict):
724:         return dict(out, reason="invalid_record", retry_write=False)
725:     if (row.get("id") != memory_id or row.get("memory") != text
726:             or row.get("user_id") != _uid_for(metadata["type"])
727:             or any(row["metadata"].get(k) != v for k, v in metadata.items())
728:             or (agent_id is not None and row.get("agent_id") != agent_id)):
729:         return dict(out, reason="mismatch", retry_write=False)
730:     return dict(out, verified=True, record=_fmt(row))
731: 
732: 
733: @mcp.tool(meta={"anthropic/alwaysLoad": True})
734: def project_status(project: str) -> dict:
735:     """查某專案目前的進度卡。開工前先呼叫；回傳含 version、pingpong、blocked_on_user、priority、paused。"""
736:     p = _proj(project)
737:     raw = [m for m in _list_all() if _match(m, project=p, type="status")]
738:     found = [_fmt(m) for m in raw]
739:     md = (raw[0].get("metadata") or {}) if raw else {}
740:     blocked, why = _blocked(TAG_STRIP.sub("", raw[0].get("memory") or "")) if raw else (False, "")
741:     prio = _priority(md)
742:     return {"project": p, "status": found[0] if found else None, "count": len(found),
743:             "version": _version(found[0]["text"]) if found else "",
744:             "pingpong": _pingpong(md) and prio != PAUSED,
745:             "blocked_on_user": blocked, "blocked_why": why, "priority": prio, "paused": prio == PAUSED}
746: 
747: 
748: def _check_done(stage: str, text: str):
749:     """小目標沒勾完不准標完成。"""
750:     if stage != "done":
751:         return
752:     left = []
753:     for ln in text.splitlines():
754:         s = None if WB_FIELD.match(ln) else WB_STEP.match(ln)
755:         if s and s.group(1) in WB_NOT_DONE:
756:             left.append(s.group(2))
757:     if left:
758:         raise ValueError(f"還有 {len(left)} 個小目標沒勾（例如「{left[0][:40]}」），不能標完成；"
759:                          "請改 stage=verifying，或先把小目標勾完再標 done")
760: 
761: 
762: @mcp.tool(meta={"anthropic/alwaysLoad": True})
763: def project_set_status(project: str, summary: str, stage: str = "", base_version: str = "", session: str = "") -> dict:
764:     """更新某專案唯一的進度卡（沒有就建立），整筆取代舊內容。已有卡時必須帶 base_version；summary 開頭的白話格式看技能 use-roundtable。"""
765:     p = _proj(project)
766:     sess = _label(session)
767:     if stage and stage not in STAGES:
768:         raise ValueError(f"stage 必須是 {STAGES}")
769:     text = "[狀態] " + _body(summary, "summary")
770:     me = current_agent.get()
771:     with _write_lock:
772:         existing = [m for m in _list_all() if _match(m, project=p, type="status")]
773:         if existing:
774:             cur = existing[0].get("memory") or ""
775:             if base_version.strip() != _version(cur):
776:                 raise ValueError("status 已被更新，或你沒帶 base_version；請先呼叫 project_status 取得最新 version。目前內容："
777:                                  + cur[:400])
778:             old_md = existing[0].get("metadata") or {}
779:             md = {"project": p, "type": "status", "stage": stage or old_md.get("stage") or "implementing", "updated_by": me,
780:                   "status_at": ""}  # Mem0 更新會合併舊 metadata，要明寫空字串才清得掉切開關時記的時間
781:             _check_done(md["stage"], text)
782:             md.update({k: old_md[k] for k in PINGPONG_KEYS + PRIORITY_KEYS + ("escalate_chain",) if k in old_md})  # 升級鏈也留著  # 使用者在白板切的乒乓開關、優先序不因更新進度被洗掉
783:             _st_update(existing[0]["id"], text, md)
784:             out = {"updated": existing[0]["id"], "by": me, "version": _version(text)}
785:             mid = existing[0]["id"]
786:         else:
787:             md = {"project": p, "type": "status", "stage": stage or "implementing", "updated_by": me}
788:             _check_done(md["stage"], text)
789:             res = _add(text, md)
790:             out = {"created": True, "by": me, "version": _version(text), "result": res}
791:             mid = _first_id(res)
792:         out["readback"] = _write_readback(mid, text, md, me if "created" in out else None)
793:     out["week_count"] = _wlog("update" if "updated" in out else "add", "status", p, mid, len(summary or ""), sess)
794:     return out
795: 
796: 
797: @mcp.tool(meta={"anthropic/alwaysLoad": True})
798: def claim_check(project: str = "", target: str = "") -> list:
799:     """查有沒有 AI 正在動某專案或目標。動手前先呼叫；有別人的有效 claim 就停下來問使用者。"""
800:     p = _proj(project) if project.strip() else None
801:     t = _norm(target) if target.strip() else None
802:     out = []
803:     for m in _list_all():
804:         if not _match(m, type="claim", project=p):
805:             continue
806:         if t and _norm((m.get("metadata") or {}).get("target")) != t:
807:             continue
808:         out.append({**_fmt(m), "stale": _age_hours(m) > CLAIM_TTL_HOURS})
809:     return out
810: 
811: 
812: @mcp.tool(meta={"anthropic/alwaysLoad": True})
813: def claim_create(project: str, target: str, summary: str, session: str = "") -> dict:
814:     """開工標記：宣告你正在動某個目標（target 寫主機或服務名）。別人有效的 claim 會拒絕，過期的可接手但要告訴使用者。
815:     Claude 串帶 session=串名：同身分另一串的有效 claim 也會拒絕（不再默默續期搶走）。"""
816:     p, t = _proj(project), _clean(target, "target", 80).lower()
817:     me = current_agent.get()
818:     sess = _label(session)
819:     text = "[進行中] " + _body(summary, "summary")
820:     md = {"project": p, "type": "claim", "target": t}
821:     if sess:
822:         md["session"] = sess
823:     with _write_lock:
824:         mine, stale = None, []
825:         for m in _claims(t):
826:             if m.get("agent_id") in _names(me):  # 舊名開的 claim 也算自己的
827:                 other_sess = (m.get("metadata") or {}).get("session") or ""
828:                 if sess and other_sess and other_sess != sess and _age_hours(m) <= CLAIM_TTL_HOURS:
829:                     raise ValueError(f"你的身分另一串 {other_sess} 已在處理 {t}，請先問使用者")
830:                 mine = m
831:             elif _age_hours(m) <= CLAIM_TTL_HOURS:
832:                 other = (m.get("metadata") or {}).get("project")
833:                 raise ValueError(f"{m.get('agent_id')} 已在處理 {t}（專案 {other}），請先問使用者")
834:             else:
835:                 stale.append(_fmt(m))
836:         if mine:
837:             _st_update(mine["id"], text, md)
838:             return {"by": me, "renewed": mine["id"], "previous": mine.get("memory"),
839:                     "warning": "你的身分原本就有這個 claim，已續期並換成新說明。若 previous 不是你這個對話寫的，"
840:                                "代表你的另一個對話可能正在做，請先問使用者。"}
841:         res = _add(text, md)
842:     out = {"by": me, "result": res}
843:     if stale:
844:         out["warning"] = "這個目標有別人已過期的 claim（見 stale_claims），你已接手，請告訴使用者。"
845:         out["stale_claims"] = stale
846:     return out
847: 
848: 
849: @mcp.tool(meta={"anthropic/alwaysLoad": True})
850: def claim_release(project: str, target: str, session: str = "") -> dict:
851:     """收工移除自己的 claim（同 target 不分專案都會放掉）。帶 session 只放這一串開的（和沒記串名的舊 claim），
852:     不動同身分其他串的；不帶 session 照舊全放。"""
853:     _proj(project)
854:     t = _clean(target, "target", 80)
855:     sess = _label(session)
856:     with _write_lock:
857:         mine = [m for m in _claims(t) if m.get("agent_id") in _names(current_agent.get())]
858:         kept = []
859:         if sess:
860:             kept = [m for m in mine if ((m.get("metadata") or {}).get("session") or sess) != sess]
861:             mine = [m for m in mine if m not in kept]
862:         for m in mine:
863:             _st_delete(m["id"])
864:     out = {"released": len(mine)}
865:     if kept:
866:         out["kept_other_sessions"] = sorted({(m.get("metadata") or {}).get("session") for m in kept})
867:     return out
868: 
869: 
870: @mcp.tool(meta={"anthropic/alwaysLoad": True})
871: def memory_add(type: str, project: str, content: str, session: str = "", operation_id: str = "") -> dict:
872:     """新增 decision（已定案的決定與原因）或 note（值得記的事實）。不要放密碼或金鑰；Claude 串帶 session=串名。
873:     可帶 operation_id（每次有意新增產生一個 UUID，逾時或沒收到回覆就用同一個重送，只會存一筆、回原 ID）；省略則每次都是新的一筆。"""
874:     sess = _label(session)
875:     if type not in TYPES_ADD:
876:         raise ValueError(f"type 只能是 {TYPES_ADD}；進度請用 project_set_status，標記請用 claim_create")
877:     tag = {"decision": "[決策] ", "note": "[筆記] "}[type]
878:     body = _body(content, "content")
879:     if any(FOOT_RE.match(x.strip()) for x in body.split("\n")):
880:         raise ValueError("「YYYY-MM-DD 使用者補充：」只能由使用者在公告欄加，內文請換個寫法")
881:     original = body
882:     if not re.match(r"\d{4}-\d{2}-\d{2}", body):  # 每一則開頭都要有時間戳（當地時間），已自帶日期的不重複加
883:         body = dt.datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M ") + body
884:     p = _proj(project)
885:     metadata = {"project": p, "type": type}
886:     me = current_agent.get()
887:     if operation_id:
888:         try:
889:             key = uuid.UUID(operation_id)
890:         except ValueError:
891:             raise ValueError("operation_id 必須是 UUID") from None
892:         # 指紋用加時間戳之前的內容，重送時才會一樣
893:         fingerprint = hashlib.sha256(json.dumps([type, p, original, sess]).encode()).hexdigest()
894:         try:
895:             row, created = STORE.add_once(_uid_for(type), me, tag + body, metadata, key, fingerprint)
896:         except BaseException:
897:             _list_invalidate()
898:             raise
899:         _list_patch((row or {}).get("id"), uid=_uid_for(type))
900:         res = _added(row)
901:         if not created:
902:             return {"by": me, "result": res, "week_count": None, "replayed": True}
903:     else:
904:         res = _add(tag + body, metadata)
905:     mid = _first_id(res)
906:     readback = _write_readback(mid, tag + body, metadata, me)
907:     return {"by": me, "result": res, "readback": readback,
908:             "week_count": _wlog("add", type, p, mid, len(body), sess)}
909: 
910: 
```
