"""模型档位单一真源（loadn/model_tiers.py）验收。

- 解析序：config.json tiers > 进程环境变量 > ~/.claude/settings.json env
- 实测口径（2026-12-11 本机 claude CLI）：档位变量 > ANTHROPIC_MODEL > 内置默认；
  default ≡ sonnet；inherit → 主模型
- 具体模型名原样（保留 [1m]）；未映射别名给 None（不臆造内置模型 ID）
- settings 缓存按 path+mtime+size 失效；table() 不含密钥
"""
from __future__ import annotations

import json
import os

import pytest

from loadn import model_tiers as mt

_NOTSET = object()
_ALL_VARS = ("ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
             "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL",
             "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_MODEL",
             "CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_BASE_URL",
             "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "loadn_home"))
    for v in _ALL_VARS:
        monkeypatch.delenv(v, raising=False)
    mt.reset_cache()
    yield
    mt.reset_cache()


def _settings(tmp_path, env: dict, model=_NOTSET, name: str = "settings.json"):
    d = tmp_path / "home" / ".claude"
    d.mkdir(exist_ok=True)
    data: dict = {"env": env}
    if model is not _NOTSET:
        data["model"] = model
    p = d / name
    p.write_text(json.dumps(data), encoding="utf-8")
    mt.reset_cache()
    return p


# ---------------------------------------------------------------- 基本形态
def test_literal_passthrough_keeps_variant():
    r = mt.resolve("glm-5.4[1m]")
    assert (r.model, r.source) == ("glm-5.4[1m]", "literal")
    assert not mt.is_alias("glm-5.4[1m]") and mt.is_alias("haiku")
    assert mt.strip_variant("glm-5.4[1m]") == "glm-5.4"
    assert mt.strip_variant("glm-5.4") == "glm-5.4"
    assert mt.has_variant("glm-5.4[1m]") and not mt.has_variant("glm-5.4")
    assert mt.resolve("").model is None and mt.resolve(None).model is None


def test_tier_vars_from_env(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_DEFAULT_FABLE_MODEL", "f-model")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", "o-model")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "s-model[1m]")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "h-model")
    got = {k: mt.resolve_model(k) for k in
           ("fable", "opus", "sonnet", "haiku", "flagship", "strong", "main",
            "fast", "default")}
    assert got == {"fable": "f-model", "flagship": "f-model", "opus": "o-model",
                   "strong": "o-model", "sonnet": "s-model[1m]", "main": "s-model[1m]",
                   "default": "s-model[1m]", "haiku": "h-model", "fast": "h-model"}
    assert mt.resolve("main").source == "env:ANTHROPIC_DEFAULT_SONNET_MODEL"


def test_small_fast_legacy_name(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_SMALL_FAST_MODEL", "old-small")
    assert mt.resolve_model("fast") == "old-small"
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "new-small")     # 新名优先
    assert mt.resolve_model("fast") == "new-small"
    assert mt.resolve("fast").source == "env:ANTHROPIC_DEFAULT_HAIKU_MODEL"


# ---------------------------------------------------------------- 来源与优先级
def test_claude_settings_fallback(tmp_path):
    _settings(tmp_path, {"ANTHROPIC_BASE_URL": "https://gw.example/api/anthropic",
                         "ANTHROPIC_AUTH_TOKEN": "tierkey1",
                         "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.4",
                         "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-5.4[1m]"},
              model="sonnet")
    r = mt.resolve("fast")
    assert (r.model, r.source) == ("glm-5.4", "claude:env.ANTHROPIC_DEFAULT_HAIKU_MODEL")
    assert mt.claude_user_model() == "sonnet"
    assert mt.resolve_model("main") == "glm-5.4[1m]"
    assert mt.resolve_model("opus") is None and mt.resolve("opus").source == "unmapped"


def test_env_beats_settings(tmp_path, monkeypatch):
    _settings(tmp_path, {"ANTHROPIC_DEFAULT_SONNET_MODEL": "from-file"})
    monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "from-env")
    assert mt.resolve_model("main") == "from-env"


def test_own_config_beats_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "from-env")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", "o-model")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "h-model")
    (tmp_path / "loadn_home").mkdir()
    (tmp_path / "loadn_home" / "config.json").write_text(json.dumps(
        {"tiers": {"fast": "own-small", "main": "strong"}}), encoding="utf-8")
    assert mt.resolve_model("fast") == "own-small"
    r = mt.resolve("main")                      # 自有值再是别名 → 顺着解析
    assert r.model == "o-model" and r.chain == "main→strong"
    # 自有值指向未映射别名 → 落到下层来源（不卡死在 None）
    (tmp_path / "loadn_home" / "config.json").write_text(json.dumps(
        {"tiers": {"main": "fable"}}), encoding="utf-8")
    assert mt.resolve_model("main") == "from-env"


def test_override_var_is_fallback_only(monkeypatch):
    """实测口径：档位变量 > ANTHROPIC_MODEL > 内置。"""
    monkeypatch.setenv("ANTHROPIC_MODEL", "glm-5.3")
    assert mt.resolve("main").model == "glm-5.3"
    assert mt.resolve("main").source == "env:ANTHROPIC_MODEL"
    monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "glm-5.4[1m]")
    assert mt.resolve("main").model == "glm-5.4[1m]"      # 档位变量赢


def test_subagent_and_inherit(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "s-model")
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "sub-model")
    assert mt.resolve_model("subagent") == "sub-model"
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "haiku")          # 别名也认
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "h-model")
    r = mt.resolve("subagent")
    assert r.model == "h-model" and r.chain.startswith("subagent→haiku")
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "inherit")
    r = mt.resolve("subagent")
    assert r.model == "s-model" and "inherit" in r.chain
    assert mt.resolve("inherit").model == "s-model"


def test_subagent_default_does_not_fall_back_to_main(tmp_path, monkeypatch):
    """subagent_default 只认专用来源，未设 → None（不替调用方回落 main）。

    resolve("subagent") 的回落链仅用于展示；引擎侧消费必须用 subagent_default——
    否则自有 config.json 的主模型会被 settings.json 的 sonnet 档顶掉。
    """
    monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "s-model")
    assert mt.subagent_default().model is None                   # main 档有值也不回落
    assert mt.resolve("subagent").model == "s-model"             # 展示链仍回落（行为不变）
    # settings.json env 块里的 CLAUDE_CODE_SUBAGENT_MODEL 也认（进程 env 未设时）
    _settings(tmp_path, {"ANTHROPIC_DEFAULT_SONNET_MODEL": "s-model",
                         "CLAUDE_CODE_SUBAGENT_MODEL": "glm-5.3-flash"})
    r = mt.subagent_default()
    assert (r.model, r.source) == ("glm-5.3-flash", "claude:env.CLAUDE_CODE_SUBAGENT_MODEL")
    # 进程 env 压过 settings.json
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "env-sub")
    assert mt.subagent_default().model == "env-sub"
    # 值是别名 → 解析；别名未映射 → 落到下一来源（与档位变量同构）→ 都没有 → None；inherit → None
    _settings(tmp_path, {"ANTHROPIC_DEFAULT_SONNET_MODEL": "s-model"})   # 清掉 settings 侧子代理变量
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "haiku")
    assert mt.subagent_default().model is None
    _settings(tmp_path, {"ANTHROPIC_DEFAULT_SONNET_MODEL": "s-model",
                         "CLAUDE_CODE_SUBAGENT_MODEL": "lower-src"})
    assert mt.subagent_default().model == "lower-src"            # 高优先未映射 → 下一来源
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "h-model")
    r = mt.subagent_default()
    assert r.model == "h-model" and r.chain == "subagent→haiku"
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "inherit")
    assert mt.subagent_default().model == "lower-src"            # inherit 让位下一来源
    _settings(tmp_path, {"ANTHROPIC_DEFAULT_SONNET_MODEL": "s-model"})
    assert mt.subagent_default().model is None
    # 自有 config.json tiers.subagent 最高优先，具体名/别名都认，inherit 让位给 env
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "env-sub")
    (tmp_path / "loadn_home").mkdir(exist_ok=True)
    own = tmp_path / "loadn_home" / "config.json"
    own.write_text(json.dumps({"tiers": {"subagent": "own-sub"}}), encoding="utf-8")
    assert mt.subagent_default().model == "own-sub"
    assert mt.subagent_default().source == "config.json:tiers.subagent"
    own.write_text(json.dumps({"tiers": {"subagent": "haiku"}}), encoding="utf-8")
    assert mt.subagent_default().model == "h-model"
    own.write_text(json.dumps({"tiers": {"subagent": "inherit"}}), encoding="utf-8")
    assert mt.subagent_default().model == "env-sub"


def test_unmapped_alias_is_none_and_apply_alias_falls_back():
    assert mt.resolve_model("haiku") is None
    assert mt.resolve("haiku").source == "unmapped"
    assert mt.apply_alias("haiku", fallback="m") == "m"      # 不把 "haiku" 原样发网关
    assert mt.apply_alias("haiku") is None
    assert mt.apply_alias("glm-5.4[1m]", fallback="m") == "glm-5.4[1m]"
    assert mt.apply_alias(None, fallback="m") == "m"


def test_alias_cycle_terminates(tmp_path):
    (tmp_path / "loadn_home").mkdir()
    (tmp_path / "loadn_home" / "config.json").write_text(json.dumps(
        {"tiers": {"main": "strong", "strong": "main"}}), encoding="utf-8")
    r = mt.resolve("main")
    assert r.model is None and r.source.startswith("unmapped")      # 不死循环、不臆造


# ---------------------------------------------------------------- 缓存与诊断
def test_settings_cache_reloads_on_change(tmp_path):
    p = _settings(tmp_path, {"ANTHROPIC_DEFAULT_HAIKU_MODEL": "aaa"})
    assert mt.resolve_model("fast") == "aaa"
    p.write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_HAIKU_MODEL": "bbbbbb"}}),
                 encoding="utf-8")                        # size 变 → 重读
    assert mt.resolve_model("fast") == "bbbbbb"
    p.write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_HAIKU_MODEL": "cccccc"}}),
                 encoding="utf-8")                        # size 不变
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns + 10 ** 9, st.st_mtime_ns + 10 ** 9))   # 仅 mtime 变 → 重读
    assert mt.resolve_model("fast") == "cccccc"


def test_bad_or_missing_settings_is_empty(tmp_path):
    assert mt.claude_settings_env() == {} and mt.claude_user_model() == ""
    d = tmp_path / "home" / ".claude"
    d.mkdir()
    (d / "settings.json").write_text("{not json", encoding="utf-8")
    assert mt.claude_settings_env() == {} and mt.claude_user_model() == ""


def test_table_has_no_secrets_and_notes_unmapped_top_model(tmp_path):
    _settings(tmp_path, {"ANTHROPIC_BASE_URL": "https://gw.example/api/anthropic",
                         "ANTHROPIC_AUTH_TOKEN": "tierkey1",
                         "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-5.4[1m]",
                         "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.4"},
              model="fable")
    t = mt.table()
    blob = json.dumps(t, ensure_ascii=False)
    assert "tierkey1" not in blob
    rows = {r["tier"]: r for r in t["tiers"]}
    assert rows["main"]["model"] == "glm-5.4[1m]" and rows["fast"]["model"] == "glm-5.4"
    assert rows["strong"]["model"] is None
    assert t["claude_model"]["model"] == "fable" and t["claude_model"]["resolved"] is None
    assert "内置模型" in t["claude_model"]["note"]
    text = mt.format_table(t)
    assert "未映射" in text and "sk-secret" not in text and "顶层 model：fable" in text


def test_endpoint_for_only_for_tier_sources(tmp_path):
    p = _settings(tmp_path, {"ANTHROPIC_BASE_URL": "https://gw.example/api/anthropic",
                             "ANTHROPIC_AUTH_TOKEN": "tierkey1",
                             "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.4"})
    assert p.exists()
    r = mt.resolve("fast")
    assert mt.endpoint_for(r) == ("https://gw.example/api/anthropic", "tierkey1")
    assert mt.endpoint_for(mt.resolve("glm-5.4")) == ("", "")      # 字面量无端点
    os.environ["ANTHROPIC_BASE_URL"] = "https://env.example/api/anthropic"
    os.environ["ANTHROPIC_API_KEY"] = "env-key"
    try:
        assert mt.endpoint_for(mt.resolve("fast")) == \
            ("https://env.example/api/anthropic", "env-key")       # env 来源优先
    finally:
        del os.environ["ANTHROPIC_BASE_URL"], os.environ["ANTHROPIC_API_KEY"]


def test_claude_default_model(tmp_path):
    assert mt.claude_default_model().model is None            # 无 settings：default 链未映射
    _settings(tmp_path, {"ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.4"}, model="haiku")
    assert mt.claude_default_model().model == "glm-5.4"
    _settings(tmp_path, {}, model="glm-9.9")                  # 顶层是具体模型名
    assert mt.claude_default_model().model == "glm-9.9"
    _settings(tmp_path, {"ANTHROPIC_DEFAULT_SONNET_MODEL": "s[1m]"})   # 无顶层 → default≡sonnet
    assert mt.claude_default_model().model == "s[1m]"


def test_protocol_of():
    assert mt.protocol_of("https://open.bigmodel.cn/api/anthropic") == "anthropic"
    assert mt.protocol_of("https://open.bigmodel.cn/api/anthropic/") == "anthropic"
    assert mt.protocol_of("https://ark.cn-beijing.volces.com/api/v3") == "openai"
    assert mt.protocol_of("") == "openai"


# ---------------------------------------------------------------- 引擎接线
def test_provider_config_small_model_follows_fast_tier(tmp_path):
    """provider_config：主模型口径不变（仍取 sonnet 档）；small_model 跟 haiku 档。"""
    _settings(tmp_path, {"ANTHROPIC_BASE_URL": "https://gw.example/api/anthropic",
                         "ANTHROPIC_AUTH_TOKEN": "k",
                         "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-5.4[1m]",
                         "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.4"})
    from loadn.providers import provider_config
    cfg = provider_config()
    assert cfg["model"] == "glm-5.4[1m]"
    assert cfg["small_model"] == "glm-5.4"          # 压缩摘要/记忆抽取/标题由此用小模型


def test_provider_config_explicit_small_model_wins(tmp_path):
    _settings(tmp_path, {"ANTHROPIC_BASE_URL": "https://gw.example/api/anthropic",
                         "ANTHROPIC_AUTH_TOKEN": "k",
                         "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.4"})
    (tmp_path / "loadn_home").mkdir()
    (tmp_path / "loadn_home" / "config.json").write_text(json.dumps(
        {"model": "mine-main", "small_model": "mine-small"}), encoding="utf-8")
    from loadn.providers import provider_config
    cfg = provider_config()
    assert (cfg["model"], cfg["small_model"]) == ("mine-main", "mine-small")


def test_provider_config_small_model_none_when_unmapped(tmp_path):
    _settings(tmp_path, {"ANTHROPIC_DEFAULT_SONNET_MODEL": "s"})
    from loadn.providers import provider_config
    assert provider_config()["small_model"] is None   # 行为同旧：小模型=主模型


def test_cli_model_arg_alias(tmp_path, monkeypatch):
    """loadn --model：具体模型名原样；别名解析；未映射别名给理由（不当模型名发出去）。"""
    from loadn.cli.main import _resolve_model_arg
    assert _resolve_model_arg("glm-9[1m]") == ("glm-9[1m]", "")
    m, why = _resolve_model_arg("opus")
    assert m is None and why == "unmapped"
    _settings(tmp_path, {"ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.4"})
    assert _resolve_model_arg(" haiku ") == ("glm-5.4", "")
    assert _resolve_model_arg("fast") == ("glm-5.4", "")
