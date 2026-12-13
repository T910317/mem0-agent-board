# 盲審包裹 J：網頁預覽版／正式版發布與回滾

你是「金魚」審查員：你對這個專案一無所知，也不該知道。只根據下面的說明和程式碼判斷，不要猜測包裹外的東西。

## 這塊在做什麼（由設計者寫的需求）
公告欄網頁有「預覽版」和「正式版」兩份。發布工具把新網頁放到預覽並登記指紋，使用者按「採用」才換正式版，可以回滾到任一版；舊分頁在換版後不能再寫入。期望：沒登記的修改擋得住、回滾不會弄丟備份、快照寫到一半當機能復原、同源檢查有效。

## 請回答
1. 第一行寫 `判定：PASS` 或 `判定：FAIL`（有任何「嚴重」或「中」等級的洞就 FAIL）。
2. 一張洞表：| # | 等級（嚴重/中/小） | 位置（檔名:行號） | 問題（白話一句） | 會造成什麼後果 | 建議修法（一句） |
3. 只列你有把握、能在下面程式碼裡指出行號的問題；猜測的放最後「不確定」段，最多 3 條。
4. 不要評論風格、命名、註解語言。

## 程式碼

### server/server.py（第 3749–4241 行）
```
3749: def _ui_file(which: str) -> str:
3750:     return os.path.join(UI_DIR, which, "board.html")
3751: 
3752: 
3753: def _ui_load_snapshot(path):
3754:     with open(path, encoding="utf-8") as f:
3755:         data = json.load(f)
3756:     files = data.get("files", {})
3757:     if data.get("schema") != 1 or set(files) | set(_UI_OPTIONAL) != set(_UI_FILES):
3758:         raise ValueError("整批版本備份格式不符")
3759:     return {n: None if files.get(n) is None else base64.b64decode(files[n], validate=True)
3760:             for n in _UI_FILES}
3761: 
3762: 
3763: def _ui_save_snapshot(path, snapshot):
3764:     data = {"schema": 1, "files": {n: None if v is None else base64.b64encode(v).decode("ascii")
3765:                                   for n, v in snapshot.items()}}
3766:     try:
3767:         with open(path + ".tmp", "w", encoding="utf-8") as f:
3768:             json.dump(data, f)
3769:             f.flush()
3770:             os.fsync(f.fileno())
3771:         os.replace(path + ".tmp", path)
3772:     finally:
3773:         if os.path.exists(path + ".tmp"):
3774:             os.unlink(path + ".tmp")
3775: 
3776: 
3777: def _ui_write_snapshot(snapshot):
3778:     for name in _UI_FILES:
3779:         path = os.path.join(UI_DIR, "stable", name)
3780:         content = snapshot[name]
3781:         try:
3782:             if content is None:
3783:                 if os.path.exists(path):
3784:                     os.unlink(path)
3785:             else:
3786:                 with open(path + ".tmp", "wb") as f:
3787:                     f.write(content)
3788:                     f.flush()
3789:                     os.fsync(f.fileno())
3790:                 os.replace(path + ".tmp", path)
3791:         finally:
3792:             if os.path.exists(path + ".tmp"):
3793:                 os.unlink(path + ".tmp")
3794: 
3795: 
3796: def _ui_recover():
3797:     journal = os.path.join(UI_DIR, "stable", "ui.transaction.json")
3798:     if os.path.isfile(journal):
3799:         _ui_write_snapshot(_ui_load_snapshot(journal))
3800:         os.unlink(journal)
3801: 
3802: 
3803: def _ui_snapshot(which):
3804:     with _ui_lock:
3805:         if which == "stable":
3806:             _ui_recover()
3807:         result = {}
3808:         for name in _UI_FILES:
3809:             path = os.path.join(UI_DIR, which, name)
3810:             if os.path.exists(path) and not os.path.isfile(path):
3811:                 raise ValueError("版本頁面不是一般檔案")
3812:             with open(path, "rb") if os.path.isfile(path) else contextlib.nullcontext(None) as f:
3813:                 result[name] = f.read() if f else None
3814:         return result
3815: 
3816: 
3817: def _ui_release_id(snapshot):
3818:     identities = []
3819:     for name, kind in zip(_UI_FILES, ("board", "memory", "release", "monitor", "usage")):
3820:         content = snapshot[name]
3821:         if content is None and name in _UI_OPTIONAL:
3822:             continue
3823:         if content is None:
3824:             raise ValueError("公告欄、記憶頁與版本紀錄須一起備齊")
3825:         version = re.search(rb'<meta name="' + kind.encode() + rb'-version" content="([^"]+)"', content)
3826:         revision = re.search(rb'<meta name="' + kind.encode() + rb'-revision" content="([^"]+)"', content)
3827:         if not version or not revision:
3828:             raise ValueError("版本頁面缺少版號或修訂編號")
3829:         identities.append((version[1], revision[1]))
3830:     if len(set(identities)) != 1:
3831:         raise ValueError("各頁面的版號或修訂編號不一致")
3832:     return identities[0]
3833: 
3834: 
3835: def _ui_backup_entries():
3836:     folder = os.path.join(UI_DIR, "stable")
3837:     if not os.path.isdir(folder):
3838:         return []
3839:     pattern = r"(?:ui\.(?:bak|rolledback)-\d{8}-\d{6}-\d{6}-[a-f0-9]{8}|board\.html\.(?:bak|rolledback)-\d{8}-\d{6}(?:-\d{6})?)"
3840:     return sorted((e.name for e in os.scandir(folder)
3841:                    if e.is_file(follow_symlinks=False) and re.fullmatch(pattern, e.name)),
3842:                   key=lambda n: n.split("-", 1)[1])
3843: 
3844: 
3845: def _ui_prune_backups():
3846:     # Prefer complete rollback history; retain newest entries within each priority.
3847:     entries = sorted(_ui_backup_entries(), key=lambda name: name.startswith("ui.bak-"))
3848:     for name in entries[:-20]:
3849:         os.unlink(os.path.join(UI_DIR, "stable", name))
3850:         _ui_bak_meta.pop(name, None)
3851: 
3852: 
3853: _ui_bak_meta = {}  # 備份檔名 → (內部流水號, 版號)；備份檔寫好就不會再改，讀一次就記住
3854: 
3855: 
3856: def _ui_bak_rev(name):
3857:     if name not in _ui_bak_meta:
3858:         try:
3859:             version, revision = _ui_release_id(_ui_load_snapshot(os.path.join(UI_DIR, "stable", name)))
3860:             _ui_bak_meta[name] = (int(revision), re.sub(r"-rc\.\d+$", "", version.decode("utf-8")))
3861:         except Exception:
3862:             _ui_bak_meta[name] = None
3863:     return _ui_bak_meta[name]
3864: 
3865: 
3866: def _ui_stable_rev(stable):
3867:     try:
3868:         return int(_ui_release_id(stable)[1])
3869:     except Exception:
3870:         return None
3871: 
3872: 
3873: def _ui_targets(current):
3874:     """可以回滾到的版本：內部流水號 → (備份檔名, 版號)。同一號有好幾份就用最新那份，不含現在的正式版。"""
3875:     out = {}
3876:     for name in _ui_backup_entries():  # 依時間排，後面的蓋掉前面的
3877:         meta = _ui_bak_rev(name) if name.startswith("ui.bak-") else None
3878:         if meta and meta[0] != current:
3879:             out[meta[0]] = (name, meta[1])
3880:     return out
3881: 
3882: 
3883: def _ui_dedupe_backups():
3884:     """同一版（內部流水號一樣、內容也一樣）的備份只留最新那份，免得 20 份的額度被重複的吃掉。"""
3885:     keep = {}
3886:     for name in reversed([n for n in _ui_backup_entries() if n.startswith("ui.bak-")]):
3887:         meta = _ui_bak_rev(name)
3888:         if not meta:
3889:             continue
3890:         if meta[0] not in keep:
3891:             keep[meta[0]] = name
3892:             continue
3893:         path, newer = (os.path.join(UI_DIR, "stable", n) for n in (name, keep[meta[0]]))
3894:         if _ui_load_snapshot(path) == _ui_load_snapshot(newer):
3895:             os.unlink(path)
3896:             _ui_bak_meta.pop(name, None)
3897: 
3898: 
3899: def _ui_stamp():
3900:     return dt.datetime.now(LOCAL_TZ).strftime("%Y%m%d-%H%M%S-%f") + "-" + secrets.token_hex(4)
3901: 
3902: 
3903: def _ui_apply(snapshot, previous):
3904:     journal = os.path.join(UI_DIR, "stable", "ui.transaction.json")
3905:     _ui_save_snapshot(journal, previous)
3906:     try:
3907:         _ui_write_snapshot(snapshot)
3908:     except Exception:
3909:         # A failed restore leaves the journal in place; readers retry recovery before serving a page.
3910:         _ui_write_snapshot(previous)
3911:         os.unlink(journal)
3912:         raise
3913:     os.unlink(journal)
3914: 
3915: 
3916: def _ui_fingerprint(snapshot):
3917:     return hashlib.sha256(json.dumps({n: None if v is None else base64.b64encode(v).decode("ascii")
3918:                                      for n, v in snapshot.items()}, sort_keys=True).encode()).hexdigest()
3919: 
3920: 
3921: def _ui_unrecorded(preview) -> str:
3922:     """放預覽要走 tools/publish_preview.py（加修訂號、寫更新紀錄、記下三頁 SHA）；
3923:     之後有人直接改預覽檔，SHA 就對不上，回傳給使用者看的原因。沒有登記檔時不檢查。"""
3924:     path = os.path.join(UI_DIR, "preview", "publish-record.json")
3925:     if not os.path.isfile(path):
3926:         return ""
3927:     try:
3928:         with open(path, encoding="utf-8") as f:
3929:             want = json.load(f)["sha256"]
3930:     except Exception:
3931:         return "放預覽登記檔讀不到，請 AI 用 publish_preview.py 重放一次"
3932:     for name in _UI_FILES:
3933:         have = None if preview[name] is None else hashlib.sha256(preview[name]).hexdigest()
3934:         if want.get(name) != have:
3935:             return "預覽版有改動還沒寫進版本更新紀錄，請 AI 用 publish_preview.py 補上後再採用"
3936:     return ""
3937: 
3938: 
3939: def _ui_blocked(preview) -> str:
3940:     try:
3941:         _ui_release_id(preview)
3942:     except ValueError as e:
3943:         return str(e)
3944:     return _ui_unrecorded(preview)
3945: 
3946: 
3947: def _ui_state() -> dict:
3948:     with _ui_lock:
3949:         preview, stable = _ui_snapshot("preview"), _ui_snapshot("stable")
3950:         current = preview == stable
3951:         blocked = "" if current else _ui_blocked(preview)
3952:         rev = _ui_stable_rev(stable)
3953:         targets = _ui_targets(rev)
3954:         return {"has_stable": any(v is not None for v in stable.values()),
3955:                 "can_promote": not current and not blocked, "current": current, "blocked": blocked,
3956:                 "can_rollback": any(rev is None or r < rev for r in targets), "stable_rev": rev,
3957:                 "rollback_to": [{"rev": r, "version": targets[r][1]} for r in sorted(targets, reverse=True)]}
3958: 
3959: 
3960: def _ui_promote() -> str:
3961:     """One release includes the board, rendered-memory template, and release history."""
3962:     with _ui_lock:
3963:         preview, stable = _ui_snapshot("preview"), _ui_snapshot("stable")
3964:         _ui_release_id(preview)
3965:         if preview == stable:
3966:             return "already-current"
3967:         unrecorded = _ui_unrecorded(preview)
3968:         if unrecorded:
3969:             raise ValueError(unrecorded)
3970:         os.makedirs(os.path.join(UI_DIR, "stable"), exist_ok=True)
3971:         stamp = _ui_stamp()
3972:         backup = os.path.join(UI_DIR, "stable", "ui.bak-" + stamp)
3973:         _ui_save_snapshot(backup, stable)
3974:         try:
3975:             _ui_apply(preview, stable)
3976:         except Exception:
3977:             if not os.path.exists(os.path.join(UI_DIR, "stable", "ui.transaction.json")):
3978:                 os.unlink(backup)
3979:             raise
3980:         _last_rollback.clear()
3981:         _ui_dedupe_backups()
3982:         _ui_prune_backups()
3983:         return stamp
3984: 
3985: 
3986: def _ui_rollback(rev=None) -> str:
3987:     """把正式版三頁整批換成某一版的備份（rev＝那一版的內部流水號）；沒指定就退到比現在舊的最新一版。
3988:     換之前把現在的正式版也存成備份，退錯了可以從更新紀錄再換回來。只換網頁，不動伺服器程式和資料。"""
3989:     with _ui_lock:
3990:         stable = _ui_snapshot("stable")
3991:         current = _ui_stable_rev(stable)
3992:         if rev is not None and rev == current:
3993:             return "already-current"
3994:         identity = _ui_fingerprint(stable)
3995:         now, root = time.monotonic(), os.path.realpath(UI_DIR)
3996:         if (rev is None and _last_rollback.get("root") == root and _last_rollback.get("fingerprint") == identity
3997:                 and now - _last_rollback.get("at", 0) < 5):
3998:             return "already-current"
3999:         targets = _ui_targets(current)
4000:         if rev is None:
4001:             older = [r for r in targets if current is None or r < current]
4002:             if not older:
4003:                 raise ValueError("沒有比現在更舊、可以回滾的備份")
4004:             rev = max(older)
4005:         if rev not in targets:
4006:             raise ValueError("找不到這一版的備份（備份最多留 20 份），沒辦法回滾到這一版")
4007:         target = _ui_load_snapshot(os.path.join(UI_DIR, "stable", targets[rev][0]))
4008:         stamp = _ui_stamp()
4009:         keep = os.path.join(UI_DIR, "stable", "ui.bak-" + stamp)
4010:         _ui_save_snapshot(keep, stable)
4011:         try:
4012:             _ui_apply(target, stable)
4013:         except Exception:
4014:             if not os.path.exists(os.path.join(UI_DIR, "stable", "ui.transaction.json")):
4015:                 os.unlink(keep)
4016:             raise
4017:         _last_rollback.update(root=root, at=time.monotonic(), fingerprint=_ui_fingerprint(target))
4018:         _ui_dedupe_backups()
4019:         _ui_prune_backups()
4020:         return stamp
4021: 
4022: 
4023: def _ui_html(which, name):
4024:     content = _ui_snapshot(which)[name]
4025:     if content is None:
4026:         return None
4027:     text = content.decode("utf-8")
4028:     text = text.replace('<meta charset="utf-8">', '<meta charset="utf-8"><meta name="rt-tz-offset" content="%g">' % TZ_HOURS, 1)
4029:     if which == "stable":
4030:         text = text.replace('href="/board/preview/versions"', 'href="/board/versions"')
4031:         text = text.replace('本次候選', '目前版本').replace('候選・尚未部署', '已共同採用', 2)
4032:         if name != "board.html":
4033:             text = text.replace('href="/board/preview/memory"', 'href="/board/memory"').replace('href="/board/preview"', 'href="/board"')
4034:             text = text.replace('記憶頁預覽', '記憶頁正式版').replace('公告欄預覽', '公告欄')
4035:             text = text.replace('href="/board/memory">看正式記憶頁', 'href="/board/preview/memory">看記憶頁預覽')
4036:             text = text.replace('href="/board/memory">正式版', 'href="/board/preview/memory">預覽版')
4037:             text = text.replace('<title>圓桌記憶｜預覽</title>', '<title>圓桌記憶｜正式版</title>')
4038:             text = text.replace('href="/board">正式公告欄', 'href="/board/preview">公告欄預覽')
4039:             text = text.replace('只改顯示，不改記憶內容。採用與回滾會和公告欄一起進行。', '公告欄、記憶頁與版本紀錄已共同採用。')
4040:     return text
4041: 
4042: 
4043: def _ui_versions() -> dict:
4044:     """只讀五頁 head 的版本資料；不查記憶、不把整頁送給版本檢查。"""
4045:     result = {}
4046:     with _ui_lock:
4047:         for edition in ("stable", "preview"):
4048:             pages = {}
4049:             for filename in _UI_FILES:
4050:                 kind = "release" if filename == "versions.html" else filename[:-5]
4051:                 try:
4052:                     with open(os.path.join(UI_DIR, edition, filename), encoding="utf-8") as stream:
4053:                         head = stream.read(4096).split("</head>", 1)[0]
4054:                 except OSError:
4055:                     continue
4056:                 meta = lambda field: (re.search(r'<meta name="' + kind + '-' + field + r'" content="([^"]*)"', head) or [None, ""])[1]
4057:                 pages[filename[:-5]] = {"version": meta("version"), "revision": meta("revision")}
4058:             result[edition] = pages
4059:     return result
4060: 
4061: 
4062: # 換版後還開著的舊頁面不能再寫入。
4063: # 送頁面時在 <head> 塞一段小程式，頁面之後送出的每個寫入都帶上「哪一種頁面:內部流水號」；
4064: # 伺服器拿去比對那一種頁面現在的流水號，對不上就回 409、什麼都不寫。部署前就開著的分頁沒有這段程式、
4065: # 帶不出版號，一樣擋下。伺服器自己產生的舊式頁面沒有流水號，改用這次啟動的代號，重啟後也算舊版。
4066: BOARD_REV_CHECK = os.environ.get("BOARD_REV_CHECK", "1") != "0"  # 設 0 整個關掉，回到不檢查
4067: _BOOT = secrets.token_hex(4)
4068: _REV_WRITE_PATHS = ("/board/send", "/board/upload", "/board/promote", "/board/rollback", "/board/api/avatar",
4069:                     "/board/preview/vote", "/board/preview/close", "/board/preview/recall", "/board/api/usage/refresh",
4070:                     "/board/api/usage/settings")
4071: def _same_origin(request, secure: bool) -> bool:
4072:     """POST 的 Origin 是不是公告欄自己：要有、要是 http／https、主機（含埠）要跟 Host 一樣；
4073:     走 HTTPS 反向代理（X-Forwarded-Proto: https）時 Origin 也要是 https。"""
4074:     origin = request.headers.get("origin", "")
4075:     host = request.headers.get("host", "")
4076:     if not origin or not host or origin == "null":
4077:         return False
4078:     parts = urllib.parse.urlsplit(origin)
4079:     if parts.scheme not in ("http", "https") or (secure and parts.scheme != "https"):
4080:         return False
4081:     return parts.netloc.lower() == host.lower() and not parts.path.strip("/")
4082: 
4083: 
4084: _REV_WRITE_PREFIXES = ("/board/api/review/", "/board/api/memory/", "/board/api/experience/", "/board/api/project/")
4085: _REV_META = re.compile(r'<meta name="(?:board|memory|release|monitor|usage)-revision" content="(\d+)"')
4086: _REV_GUARD_JS = """<script>(function(){var T=%s,F=window.fetch;
4087: function stale(){if(document.getElementById('board-stale'))return;var d=document.createElement('div');d.id='board-stale';d.setAttribute('role','alert');
4088: d.style.cssText='position:fixed;top:0;left:0;right:0;z-index:2147483647;padding:10px 16px;background:#b42318;color:#fff;font:15px/1.5 system-ui,sans-serif;display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;justify-content:center';
4089: d.appendChild(document.createTextNode('這個頁面是舊版，剛才的動作沒有送出。寫到一半的字先複製起來，再重新載入。'));
4090: var b=document.createElement('button');b.type='button';b.textContent='重新載入';b.style.cssText='font:inherit;padding:4px 14px;border:0;border-radius:8px;cursor:pointer';
4091: b.onclick=function(){location.reload()};d.appendChild(b);(document.body||document.documentElement).appendChild(d);b.focus()}
4092: window.fetch=function(u,o){o=o||{};var m=String(o.method||(u&&u.method)||'GET').toUpperCase();
4093: if(m!=='GET'&&m!=='HEAD'){var h=new Headers(o.headers||(u&&u.headers)||{});h.set('X-Board-Rev',T);o=Object.assign({},o,{headers:h})}
4094: return F.call(this,u,o).then(function(r){if(r.status===409&&r.headers.get('X-Board-Stale'))stale();return r})};
4095: document.addEventListener('submit',function(e){var f=e.target;if(!f||String(f.method).toLowerCase()!=='post')return;
4096: var i=f.querySelector('input[name=_board_rev]');if(!i){i=document.createElement('input');i.type='hidden';i.name='_board_rev';f.appendChild(i)}i.value=T},true)})();</script>"""
4097: 
4098: 
4099: def _page_token(which, text):
4100:     """這個頁面的版號：正式版／預覽版的頁面用內部流水號，伺服器自己產生的舊式頁面用這次啟動的代號。"""
4101:     m = _REV_META.search(text)
4102:     return f"{which}:{m[1]}" if m and which in ("stable", "preview") else "legacy:" + _BOOT
4103: 
4104: 
4105: def _rev_guard(text, which):
4106:     """把帶版號的小程式塞進 <head> 最前面，要比頁面自己的程式先跑。"""
4107:     script = _REV_GUARD_JS % json.dumps(_page_token(which, text))
4108:     m = re.search(r"<head[^>]*>", text, re.I)
4109:     return text[:m.end()] + script + text[m.end():] if m else script + text
4110: 
4111: 
4112: def _rev_stale(token) -> str:
4113:     """寫入請求帶的版號是不是現在的版本；是就回空字串，不是就回給使用者看的原因。"""
4114:     which, _, rev = (token or "").partition(":")
4115:     if which in ("stable", "preview"):
4116:         snap = _ui_snapshot(which)
4117:         now = {m[1] for c in snap.values() if c is not None for m in [_REV_META.search(c.decode("utf-8", "replace"))] if m}
4118:         if rev in now:
4119:             return ""
4120:         ver = re.search(rb'<meta name="board-version" content="([^"]+)"', snap.get("board.html") or b"")
4121:         label = "正式版" if which == "stable" else "預覽版"
4122:         return (f"這個頁面是舊版，{label}已經換成 {ver[1].decode() if ver else '新版'}。"
4123:                 "剛才的動作沒有送出，請重新載入後再做一次（寫到一半的字先複製起來）。")
4124:     if which == "legacy" and rev == _BOOT:
4125:         return ""
4126:     return "這個頁面是更新前打開的，剛才的動作沒有送出。請重新載入後再做一次（寫到一半的字先複製起來）。"
4127: 
4128: 
4129: BOARD_TEMPLATE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
4130: <title>圓桌公告欄</title><style>
4131: :root{{--bg:#f4f5f7;--card:#fff;--tx:#161b26;--mut:#5b6577;--bd:#dde1e8;--ac:#2456d6;--hot:#c2410c;--hotbg:#fff3ea;
4132: --c-claude:#2456d6;--c-codex:#0f7a4b;--c-hermes:#7a3fc4;--c-user:#b45309;--c-other:#5b6577}}
4133: @media(prefers-color-scheme:dark){{:root{{--bg:#0f131a;--card:#171c26;--tx:#e8ebf1;--mut:#a0a9ba;--bd:#2a3342;--ac:#7aa2ff;--hot:#ff9a5c;--hotbg:#2a1d14;
4134: --c-claude:#7aa2ff;--c-codex:#4fd39b;--c-hermes:#c39bff;--c-user:#ffb454;--c-other:#a0a9ba}}}}
4135: *{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--tx);font:16px/1.65 system-ui,-apple-system,"Segoe UI","Noto Sans TC","PingFang TC","Microsoft JhengHei",sans-serif}}
4136: main{{max-width:760px;margin:0 auto;padding:20px 16px 80px}}
4137: header{{display:flex;flex-wrap:wrap;align-items:baseline;gap:6px 14px;margin-bottom:6px}}h1{{font-size:24px;margin:0;letter-spacing:.02em}}
4138: .sum{{color:var(--mut);font-size:14px}}.sum .hot{{color:var(--hot);font-weight:700}}
4139: h2{{font-size:13px;font-weight:700;color:var(--mut);letter-spacing:.12em;margin:28px 0 10px}}
4140: .panel{{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:6px 14px}}
4141: ul{{list-style:none;margin:0;padding:0}}.claim{{padding:10px 0;border-top:1px solid var(--bd)}}.claim:first-child{{border-top:0}}
4142: .claim.old{{opacity:.6}}.ct{{display:flex;flex-wrap:wrap;align-items:center;gap:8px}}.tg{{font-size:17px;font-family:ui-monospace,Consolas,monospace}}
4143: .cs{{color:var(--mut);font-size:14px;margin-top:2px;overflow-wrap:anywhere}}.none{{padding:12px 0;color:var(--mut)}}
4144: .who{{display:inline-block;font-size:13px;font-weight:700;padding:1px 9px;border-radius:99px;border:1px solid currentColor}}
4145: .w-claude{{color:var(--c-claude)}}.w-codex{{color:var(--c-codex)}}.w-hermes{{color:var(--c-hermes)}}.w-user{{color:var(--c-user)}}.w-other{{color:var(--c-other)}}
4146: .when{{margin-left:auto;color:var(--mut);font-size:13px;white-space:nowrap}}
4147: .chips{{display:flex;flex-wrap:wrap;gap:8px;margin:6px 0 4px}}.chip{{font:inherit;font-size:14px;padding:5px 14px;border-radius:99px;border:1px solid var(--bd);background:var(--card);color:var(--tx);cursor:pointer}}
4148: .chip.on{{background:var(--ac);border-color:var(--ac);color:#fff}}.chip:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible,summary:focus-visible{{outline:2px solid var(--ac);outline-offset:2px}}
4149: .day{{font-size:13px;color:var(--mut);margin:22px 0 8px;display:flex;align-items:center;gap:10px}}.day:after{{content:"";flex:1;height:1px;background:var(--bd)}}
4150: .msg{{display:flex;gap:12px;background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:14px;margin:10px 0}}
4151: .msg.urgent{{border-color:var(--hot);background:var(--hotbg)}}.av{{flex:none;width:38px;height:38px;border-radius:50%;display:grid;place-items:center;font-weight:800;border:2px solid currentColor}}
4152: .mc{{min-width:0;flex:1}}.line{{display:flex;flex-wrap:wrap;align-items:center;gap:6px}}.arrow{{color:var(--mut)}}
4153: h3{{font-size:17px;line-height:1.45;margin:6px 0 2px;overflow-wrap:anywhere}}.b{{white-space:pre-wrap;overflow-wrap:anywhere;opacity:.88;margin-top:4px}}
4154: .ref{{font-size:13px;color:var(--mut);margin-top:6px;overflow-wrap:anywhere}}.tags{{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}}
4155: .tag{{font-size:12.5px;color:var(--mut);border:1px solid var(--bd);border-radius:6px;padding:0 8px}}.tag.hot{{color:var(--hot);border-color:var(--hot);font-weight:700}}
4156: details{{margin-top:22px}}summary{{cursor:pointer;font-weight:700;padding:10px 14px;background:var(--card);border:1px solid var(--bd);border-radius:12px}}
4157: form{{display:grid;gap:10px;padding:14px;background:var(--card);border:1px solid var(--bd);border-top:0;border-radius:0 0 12px 12px}}
4158: input,select,textarea,.send{{font:inherit;padding:10px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--tx)}}
4159: .send{{background:var(--ac);border-color:var(--ac);color:#fff;font-weight:700;cursor:pointer}}[hidden]{{display:none!important}}
4160: @media(max-width:480px){{.msg{{padding:12px;gap:10px}}.av{{width:32px;height:32px}}.when{{margin-left:0}}}}
4161: nav{{display:flex;gap:6px;margin-bottom:10px}}nav a{{padding:6px 16px;border-radius:99px;border:1px solid var(--bd);background:var(--card);color:var(--tx);text-decoration:none;font-size:15px}}
4162: nav a.on{{background:var(--ac);border-color:var(--ac);color:#fff}}
4163: .b a,.cs a,h3 a{{color:var(--ac);text-decoration:underline;overflow-wrap:anywhere}}
4164: .b{{line-height:1.85}}pre.blk{{margin:10px 0 2px;padding:10px 12px;background:var(--bg);border:1px solid var(--bd);border-left:4px solid var(--ac);border-radius:8px;overflow-x:auto;white-space:pre}}
4165: pre.blk code{{border:0;padding:0;background:none}}
4166: code{{font:13.5px ui-monospace,Consolas,monospace;background:var(--bg);border:1px solid var(--bd);border-radius:5px;padding:0 5px;overflow-wrap:anywhere}}
4167: .fab{{position:fixed;right:max(16px,env(safe-area-inset-right,0px));bottom:max(16px,env(safe-area-inset-bottom,0px));z-index:6;background:var(--ac);color:#fff;border:0;border-radius:99px;padding:12px 20px;font:inherit;font-weight:700;box-shadow:0 4px 16px rgba(0,0,0,.35);cursor:pointer}}
4168: .drawer{{position:fixed;top:0;right:0;bottom:0;z-index:7;width:min(400px,100vw);background:var(--card);border-left:1px solid var(--bd);box-shadow:-8px 0 28px rgba(0,0,0,.35);padding:calc(14px + env(safe-area-inset-top,0px)) 16px 16px;overflow-y:auto}}
4169: .dh{{display:flex;align-items:baseline;gap:8px;margin-bottom:12px}}.dsub{{color:var(--mut);font-size:13px}}.dx{{margin-left:auto;font:inherit;background:none;border:1px solid var(--bd);border-radius:8px;color:var(--tx);padding:2px 10px;cursor:pointer}}
4170: .drawer form{{padding:0;border:0;background:none;border-radius:0}}
4171: </style></head><body><main>
4172: <nav><a href="/board" class="on">公告欄</a><a href="/board/memory">記憶總覽</a><a href="/board/preview">預覽新版</a></nav>
4173: <header><h1>圓桌公告欄</h1><div class="sum">{n_claims} 台機器有人在動　<span class="hot">{n_todo} 則待處理</span>　共 {n_msgs} 則留言　當地時間，每 20 秒自動更新</div></header>
4174: <h2>誰正在動哪台機器</h2><div class="panel"><ul>{claims}</ul></div>
4175: <h2>留言</h2><div class="chips">{chips}</div>
4176: {rows}
4177: <button type="button" class="fab" id="fab">✉ 留言給 AI</button>
4178: <aside class="drawer" id="drawer" hidden aria-label="留言給 AI"><div class="dh"><b>留言給 AI</b><span class="dsub">以 user 身分送出</span><button type="button" class="dx" id="dx" aria-label="關閉">✕</button></div>
4179: <form method="post" action="/board/send">
4180: <select name="to" id="to" aria-label="收件人"><option>all</option>{opts}</select>
4181: <input name="subject" id="subject" maxlength="80" placeholder="一句話講結論（80 字內）" required>
4182: <textarea name="body" id="body" rows="6" maxlength="600" placeholder="補充（可不填）"></textarea><button class="send">送出</button></form></aside>
4183: </main><script>
4184: const chips=document.querySelectorAll('.chip');chips.forEach(c=>c.onclick=()=>{{chips.forEach(x=>x.classList.remove('on'));c.classList.add('on');
4185: const f=c.dataset.f;document.querySelectorAll('.msg').forEach(m=>m.hidden=!!f&&m.dataset.from!==f&&m.dataset.to!==f)}});
4186: const dr=document.getElementById('drawer'),fab=document.getElementById('fab');
4187: function openDr(){{dr.hidden=false;fab.hidden=true;document.getElementById('subject').focus()}}
4188: function closeDr(){{dr.hidden=true;fab.hidden=false}}
4189: fab.onclick=openDr;document.getElementById('dx').onclick=closeDr;
4190: document.addEventListener('keydown',e=>{{if(e.key==='Escape'&&!dr.hidden)closeDr()}});
4191: setInterval(()=>{{const a=document.activeElement;if((!a||a.tagName==='BODY'||a.classList.contains('chip'))&&dr.hidden)location.reload()}},20000)
4192: </script></body></html>"""
4193: 
4194: 
4195: TYPE_LABEL = {"message": "訊息", "decision": "決策", "note": "筆記", "status": "進度", "claim": "告示牌"}
4196: TYPE_ORDER = ["message", "decision", "note", "status", "claim"]
4197: TAG_STRIP = re.compile(r"^(\s*\[[^\]]{1,6}\]\s*)+")
4198: 
4199: 
4200: def _avatar_info(name: str) -> tuple[str, int]:
4201:     labels = {"user": "人"}
4202:     hue = 0
4203:     for char in name:
4204:         hue = (hue * 31 + ord(char)) % 360
4205:     return labels.get(name, name[:2].upper() or "?"), hue
4206: 
4207: 
4208: def _preview_tw(ts) -> str:
4209:     try:
4210:         value = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
4211:         if value.tzinfo is None:
4212:             value = value.replace(tzinfo=dt.timezone.utc)
4213:         return value.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
4214:     except Exception:
4215:         return "時間未記錄"
4216: 
4217: 
4218: LEGACY_CODEX_DEVICE: dict = {}  # 舊資料作者更正表（記憶編號 → 身分），只改顯示、不改資料
4219: 
4220: 
4221: def _group_label(to: str) -> str:
4222:     """群組地址（codex＝所有 codex-*）顯示成「全部 Codex」，其他照原樣；好幾位用「、」接起來。"""
4223:     if len(_tos(to)) > 1:
4224:         return "、".join(_group_label(x) for x in _tos(to))
4225:     return f"全部 {to[:1].upper()}{to[1:]}" if to in _groups() and to not in set(TOKENS.values()) else to
4226: 
4227: 
4228: FOOT_PARTS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2}) 使用者補充：(.*)$")
4229: 
4230: 
4231: def _feet_html(feet: list) -> str:
4232:     """記憶底下的註腳：日期＋「使用者補充」，小字排在原文下面；沒有註腳也留一個空框給頁面加。"""
4233:     out = []
4234:     for x in feet:
4235:         p = FOOT_PARTS_RE.match(x)
4236:         if p:
4237:             out.append(f'<div class="foot"><span class="fd">{int(p[2])}/{int(p[3])} 使用者補充</span>'
4238:                        f'<span class="ft">{_rich(p[4])}</span></div>')
4239:     return f'<div class="feet">{"".join(out)}</div>'
4240: 
4241: 
```

### tools/publish_preview.py（第 1–245 行）
```
1: #!/usr/bin/env python3
2: """把公告欄的新頁面放上預覽版的唯一入口：換新版號、三頁版號同步、寫一筆版本更新紀錄、留備份。
3: 
4: 在伺服器上（安裝資料夾）：
5:   python3 tools/publish_preview.py --by claude \
6:       --note "給使用者看的白話說明" --note "第二點" \
7:       [--board 新的board.html] [--memory 新的memory.html] [--versions 新的versions.html] [--monitor 新的monitor.html] [--usage 新的usage.html] [--version X.Y.Z] [--dry-run]
8: 
9: - 每執行一次就是一個新版號：只是修正就不給 --version，自動把最後一碼加一（1.5.0 → 1.5.1）；
10:   加了新功能就用 --version 把中間那碼加一（1.4.0 → 1.5.0）；要跳第一碼先問使用者。
11:   給人看的地方（版本紀錄、版本列、採用／回滾提示）只寫 vX.Y.Z，不寫修訂、rc。
12: - 三頁的 *-revision 是程式用的內部流水號（採用、回滾、標「正式版已包含」靠它），每次一起加一，不顯示。
13: - --note 必填，至少一點；寫「改了什麼、使用者會看到什麼」，不寫內部代號。
14: - 紀錄插在 versions.html 的 <!-- releases --> 標記下面，最新在上。
15: - 只動 ui/preview。正式版只能由使用者在預覽頁按「採用成正式版」，AI 不 promote／rollback。
16: - 舊的三頁先備份到 data/preview-history/<時間>-r<舊流水號>/，還原就把那三個檔複製回 ui/preview
17:   （還原後預覽會顯示「有改動還沒寫進紀錄」，要再跑一次本工具登記）。
18: - 放完會寫 ui/preview/publish-record.json（三頁 SHA）；server 用它檢查預覽是否被直接改過，沒登記的改動不能採用。
19: - 只改了 server.py（沒動頁面）也要跑一次，--note 寫後端改了什麼，紀錄才不會漏。
20: - 這版有動到後端程式、資料庫或資料格式、依賴套件、架構，就加 --impact backend／db／deps／arch（可多個）。
21:   紀錄會標紅字「⚠ 這版動到…」，使用者回滾或採用時確認視窗會特別警告。
22: """
23: import argparse
24: import datetime as dt
25: import fcntl
26: import hashlib
27: import html
28: import json
29: import os
30: import re
31: import shutil
32: import sys
33: 
34: ROOT = os.environ.get("MEM0_MCP_ROOT", os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "data")))
35: PREVIEW = os.path.join(ROOT, "ui", "preview")
36: HISTORY = os.path.join(ROOT, "preview-history")
37: RECORD = os.path.join(PREVIEW, "publish-record.json")
38: PAGES = (("board.html", "board"), ("memory.html", "memory"), ("versions.html", "release"), ("monitor.html", "monitor"), ("usage.html", "usage"))  # 10/23 加監控頁、10/25 加額度頁
39: MARK = "<!-- releases -->"
40: IMPACT = {"backend": "後端程式", "db": "資料庫或資料格式", "deps": "依賴套件", "arch": "架構"}
41: def _tz_hours():
42:     """跟伺服器同一個時區：先看環境變數，再看安裝資料夾的 .env，都沒有就 8。
43:     .env 照 docker compose 的寫法讀：值可以加單／雙引號，沒加引號時「空白＋#」之後是註解，同名寫兩次以後面的為準。"""
44:     raw = os.environ.get("TZ_OFFSET_HOURS", "").strip()
45:     if not raw:
46:         try:
47:             with open(os.path.join(ROOT, os.pardir, ".env"), encoding="utf-8") as f:
48:                 for line in f:
49:                     line = line.strip()
50:                     if line.startswith("export "):
51:                         line = line[7:].lstrip()
52:                     key, eq, v = line.partition("=")
53:                     if key.strip() != "TZ_OFFSET_HOURS" or not eq:
54:                         continue
55:                     v = v.strip()
56:                     if v[:1] in ("'", '"'):
57:                         end = v.find(v[0], 1)
58:                         v = v[1:end] if end > 0 else v[1:]
59:                     else:
60:                         v = re.split(r"\s+#", v, maxsplit=1)[0]
61:                     raw = v.strip()
62:         except OSError:
63:             pass
64:     if not raw:
65:         return 8.0
66:     try:
67:         return float(raw)
68:     except ValueError:
69:         sys.exit("TZ_OFFSET_HOURS 不是數字：%r（例如 8、-5、5.5）" % raw)
70: 
71: 
72: TPE = dt.timezone(dt.timedelta(hours=_tz_hours()))
73: 
74: 
75: def fail(msg):
76:     sys.exit("放預覽失敗：" + msg)
77: 
78: 
79: def head_meta(text, kind, field):
80:     """只看 <head>，避免抓到頁面 JS 裡長得像 meta 的字串。"""
81:     head = text.split("</head>", 1)[0]
82:     m = re.search(r'<meta name="%s-%s" content="([^"]+)">' % (kind, field), head)
83:     return m.group(1) if m else None
84: 
85: 
86: def set_head_meta(text, kind, field, value):
87:     head, sep, rest = text.partition("</head>")
88:     new, n = re.subn(r'(<meta name="%s-%s" content=")[^"]+(">)' % (kind, field),
89:                      lambda m: m.group(1) + value + m.group(2), head, count=1)
90:     if n != 1:
91:         fail("%s 頁面 <head> 裡找不到 %s-%s" % (kind, kind, field))
92:     return new + sep + rest
93: 
94: 
95: def sha(data):
96:     return hashlib.sha256(data).hexdigest()
97: 
98: 
99: def write_atomic(path, data):
100:     tmp = path + ".publish-tmp"
101:     with open(tmp, "wb") as f:
102:         f.write(data)
103:         f.flush()
104:         os.fsync(f.fileno())
105:     os.chmod(tmp, 0o664)
106:     os.replace(tmp, path)
107: 
108: 
109: def main():
110:     ap = argparse.ArgumentParser(description="放公告欄預覽版並自動寫版本更新紀錄")
111:     ap.add_argument("--by", required=True, help="誰放的（圓桌名字，例如 claude、codex-laptop）")
112:     ap.add_argument("--note", action="append", default=[], help="白話說明，一點一個 --note")
113:     ap.add_argument("--board", help="新的 board.html（不給就沿用預覽現有的）")
114:     ap.add_argument("--memory", help="新的 memory.html")
115:     ap.add_argument("--versions", help="新的 versions.html（只有改版本頁版面時才需要）")
116:     ap.add_argument("--monitor", help="新的 monitor.html（監控頁）")
117:     ap.add_argument("--usage", help="新的 usage.html（額度頁）")
118:     ap.add_argument("--version", help="指定版號 X.Y.Z（要比現在的預覽版大）。加新功能升中間那碼；跳第一碼先問使用者。不給就把最後一碼加一（只是修正）")
119:     ap.add_argument("--impact", action="append", default=[], choices=sorted(IMPACT),
120:                     help="這版動到哪裡：backend 後端程式、db 資料庫或資料格式、deps 依賴套件、arch 架構（可多個）")
121:     ap.add_argument("--dry-run", action="store_true", help="只顯示會怎麼改，不寫檔")
122:     a = ap.parse_args()
123: 
124:     notes = [n.strip() for n in a.note if n.strip()]
125:     if not notes:
126:         fail("至少要一個 --note，說明這次改了什麼")
127:     if any(len(n) > 400 for n in notes):
128:         fail("每個 --note 400 字以內，太長請拆開")
129:     if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", a.by):
130:         fail("--by 請填圓桌名字（小寫英數與 -）")
131:     impact = [k for k in IMPACT if k in a.impact]
132:     if not impact and any(re.search(r"後端|server\.py|伺服器|資料庫|套件|架構", n) for n in notes):
133:         print("注意：說明提到後端／伺服器／資料庫，但沒加 --impact；真的有動到請加，回滾時才會警告使用者。")
134: 
135:     if not a.dry_run:  # dry-run 只計算、不建資料夾也不寫鎖檔
136:         os.makedirs(HISTORY, exist_ok=True)
137:         lock = open(os.path.join(HISTORY, ".lock"), "a")  # 用 a 開，不截斷既有內容
138:         fcntl.flock(lock, fcntl.LOCK_EX)
139: 
140:     given = {"board.html": a.board, "memory.html": a.memory, "versions.html": a.versions, "monitor.html": a.monitor, "usage.html": a.usage}
141:     old, missing = {}, set()
142:     for name, _ in PAGES:
143:         p = os.path.join(PREVIEW, name)
144:         if not os.path.isfile(p) and given[name]:  # 第一次放這一頁（例如 10/23 新加的監控頁）：舊檔不存在也可以
145:             old[name] = b""
146:             missing.add(name)
147:             continue
148:         with open(p, "rb") as f:
149:             old[name] = f.read()
150: 
151:     if os.path.isfile(RECORD):
152:         with open(RECORD, encoding="utf-8") as f:
153:             rec = json.load(f)
154:         drift = [n for n, _ in PAGES if n not in missing and rec.get("sha256", {}).get(n) != sha(old[n])]
155:         if drift:
156:             print("注意：上次登記後，預覽的 %s 被直接改過；這次的 --note 要把那些改動也寫進去。" % "、".join(drift))
157: 
158:     new = dict(old)
159:     for name, src in given.items():
160:         if src:
161:             with open(src, "rb") as f:
162:                 new[name] = f.read()
163:     text = {n: new[n].decode("utf-8") for n, _ in PAGES}
164: 
165:     revs = []
166:     for name, kind in PAGES:
167:         r = head_meta(text[name], kind, "revision")
168:         if not r or not r.isdigit():
169:             fail("%s 沒有 %s-revision" % (name, kind))
170:         revs.append(int(r))
171:     # 版號只用 X.Y.Z：每放一次預覽就是新的一號，採用就是那一號上正式版
172:     base = re.sub(r"-rc\.\d+$", "", head_meta(old["board.html"].decode("utf-8"), "board", "version") or "")
173:     if not re.fullmatch(r"\d+\.\d+\.\d+", base):
174:         fail("現在的預覽版號看不懂：%r" % base)
175:     cur = tuple(int(x) for x in base.split("."))
176:     if a.version:
177:         if not re.fullmatch(r"\d+\.\d+\.\d+", a.version):
178:             fail("--version 只能是 X.Y.Z 三段數字（不加 -rc）：%r" % a.version)
179:         if tuple(int(x) for x in a.version.split(".")) <= cur:
180:             fail("--version %s 要比現在的預覽版 %s 大" % (a.version, base))
181:         version = a.version
182:     else:
183:         version = "%d.%d.%d" % (cur[0], cur[1], cur[2] + 1)
184:     vt = text["versions.html"]
185:     if vt.count(MARK) != 1:
186:         fail("versions.html 要剛好有一個 %s 標記" % MARK)
187:     if re.search(r"<h3>v%s<" % re.escape(version), vt):
188:         fail("v%s 已經有紀錄，換一個版號" % version)
189:     listed = {int(x) for x in re.findall(r'<section class="rel[^"]*" data-rev="(\d+)"', vt)}
190:     # 內部流水號一路往上加；已經有人手動把某頁改成新號但沒寫紀錄，就用那個號補登
191:     top = max(revs)
192:     target = top if top not in listed else top + 1
193:     if target in listed:
194:         fail("內部流水號 %d 已經有紀錄" % target)
195: 
196:     now = dt.datetime.now(TPE)
197:     # data-rev 只給程式比對用（採用、回滾、標「正式版已包含」），畫面上只寫 vX.Y.Z
198:     entry = ('<section class="rel" data-rev="%d"%s id="r%d"><h3>v%s<span class="badge" data-badge></span></h3>'
199:              '<p>%s放上預覽 · 負責：%s</p>%s<ul>%s</ul></section>'
200:              % (target, ' data-impact="%s"' % ",".join(impact) if impact else "", target, html.escape(version),
201:                 now.strftime("%Y-%m-%d %H:%M"), html.escape(a.by),
202:                 '<p class="impact">⚠ 這版動到：%s</p>' % "、".join(IMPACT[k] for k in impact) if impact else "",
203:                 "".join("<li>%s</li>" % html.escape(n) for n in notes)))
204:     vt = vt.replace(MARK, MARK + "\n" + entry, 1)
205:     vt, _ = re.subn(r"(<b data-now>)[^<]*(</b>)", lambda m: "%sv%s%s" % (m.group(1), html.escape(version), m.group(2)), vt, count=1)
206:     text["versions.html"] = vt
207: 
208:     for name, kind in PAGES:
209:         t = set_head_meta(text[name], kind, "revision", str(target))
210:         text[name] = set_head_meta(t, kind, "version", version)
211:     out = {n: text[n].encode("utf-8") for n, _ in PAGES}
212: 
213:     changed = [n for n, _ in PAGES if out[n] != old[n]]
214:     print("v%s → v%s（內部流水號 %s → %d）；會改：%s" % (base, version, "/".join(map(str, revs)), target, "、".join(changed)))
215:     print("紀錄：" + entry)
216:     if a.dry_run:
217:         print("（dry-run，沒有寫檔）")
218:         return
219: 
220:     backup = os.path.join(HISTORY, "%s-r%d" % (now.strftime("%Y%m%d-%H%M%S-%f"), max(revs)))
221:     os.makedirs(backup)
222:     for name, _ in PAGES:
223:         if name not in missing:
224:             shutil.copy2(os.path.join(PREVIEW, name), os.path.join(backup, name))
225:     with open(os.path.join(backup, "publish.json"), "w", encoding="utf-8") as f:
226:         json.dump({"by": a.by, "at": now.isoformat(), "from": revs, "to": target, "notes": notes}, f, ensure_ascii=False, indent=1)
227: 
228:     for name, _ in PAGES:
229:         write_atomic(os.path.join(PREVIEW, name), out[name])
230:     record = {"revision": target, "version": version, "by": a.by, "at": now.isoformat(),
231:               "sha256": {n: sha(out[n]) for n, _ in PAGES}}
232:     write_atomic(RECORD, json.dumps(record, ensure_ascii=False, indent=1).encode("utf-8"))
233: 
234:     for name, kind in PAGES:  # 讀回核對
235:         with open(os.path.join(PREVIEW, name), "rb") as f:
236:             back = f.read()
237:         if sha(back) != record["sha256"][name] or head_meta(back.decode("utf-8"), kind, "revision") != str(target):
238:             fail("%s 讀回不符，請用備份 %s 還原" % (name, backup))
239:     print("完成：預覽版現在是 v%s（內部流水號 %d）。備份在 %s" % (version, target, backup))
240:     print("還原：cp %s/{%s}.html %s/ 之後再跑一次本工具登記" % (backup, ",".join(n[:-len(".html")] for n, _ in PAGES), PREVIEW))
241:     print("提醒：到 /board/preview 確認畫面，再請使用者決定要不要按「採用成正式版」。")
242: 
243: 
244: if __name__ == "__main__":
245:     main()
```
