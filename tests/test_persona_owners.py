"""使用合成人格和記憶體儲存，驗證個別人格的寫入對照。"""
import pytest
import server as app


@pytest.fixture()
def personas(monkeypatch):
    rows = []
    def put(uid, actor, text, metadata):
        rows.append({"id": str(len(rows)), "memory": text, "metadata": metadata})

    mapping = app._persona_config({"PERSONA_NAMES": "alpha,beta,gamma",
                                   "PERSONA_OWNERS": "writer-a:alpha,beta;writer-b:gamma"})
    monkeypatch.setattr(app, "PERSONA_OWNERS", mapping)
    monkeypatch.setattr(app, "ALIAS_SETS", [{"writer-a", "old-a"}])
    monkeypatch.setattr(app, "_list_uid", lambda uid: list(rows))
    monkeypatch.setattr(app, "_st_add", put)
    token = app.current_agent.set("old-a")
    try:
        yield rows
    finally:
        app.current_agent.reset(token)


def test_alias_can_update_assigned_names_and_read_back(personas):
    for name in ("Alpha", "Beta"):
        assert app.persona_put(name, "notes", "簡短說明")["changed"]
        assert not app.persona_put(name, "notes", "簡短說明")["changed"]
        assert app.persona_get(name, "notes")["text"] == "簡短說明"
    assert len(personas) == 2


def test_writer_cannot_replace_another_persona(personas):
    app.current_agent.set("writer-b")
    app.persona_put("gamma", "soul", "原稿")
    app.current_agent.set("writer-a")
    for name in ("gamma", "default", "unknown"):
        with pytest.raises(ValueError, match="權限"):
            app.persona_put(name, "soul", "另一份")
    assert app.persona_get("gamma")["text"] == "原稿"
    assert len(personas) == 1


@pytest.mark.parametrize("mapping", ["", "writer-a", "writer-a:alpha;writer-b:",
                                     "writer-a:alpha,delta", "writer-a:default", "writer-a:alpha,"])
def test_invalid_mapping_disables_all_writes(mapping, capsys):
    assert not app._persona_config({"PERSONA_NAMES": "alpha,default",
                                    "PERSONA_OWNERS": mapping, "PERSONA_WRITERS": "writer-a"})
    warning = capsys.readouterr().out
    assert "寫入已停用" in warning and "writer-a" not in warning


def test_only_explicit_mapping_grants_access():
    assert app._persona_config({"PERSONA_NAMES": "a,b", "PERSONA_WRITERS": "legacy",
                                "PERSONA_OWNERS": " Author : A ;author:b"}) == {"author": {"a", "b"}}
