"""Configuration, provider presets, API key resolution, and Termux detection."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class ProviderPreset:
    name: str
    label: str
    protocol: str  # "anthropic" or "openai"
    base_url: str
    default_model: str
    suggested_models: Tuple[str, ...]
    env_var: str
    requires_key: bool = True
    extra_headers: Tuple[Tuple[str, str], ...] = ()
    free_models: Tuple[str, ...] = ()


PROVIDERS: Dict[str, ProviderPreset] = {
    "anthropic": ProviderPreset(
        name="anthropic",
        label="Anthropic (Claude)",
        protocol="anthropic",
        base_url="https://api.anthropic.com",
        default_model="claude-sonnet-5-6",
        suggested_models=(
            "claude-sonnet-5-6",
            "claude-opus-5-6",
            "claude-haiku-5-5",
        ),
        env_var="ANTHROPIC_API_KEY",
    ),
    "openrouter": ProviderPreset(
        name="openrouter",
        label="OpenRouter (multi-model)",
        protocol="openai",
        base_url="https://openrouter.ai/api/v1",
        default_model="z-ai/glm-5.3:free",
        suggested_models=(
            "z-ai/glm-5.3:free",
            "recursive/flint-v1.1:free",
            "nvidia/nemotron-3-ultra-550b-a55b:free",
            "nvidia/nemotron-3.5-super-vl:free",
            "nvidia/nemotron-3.5-lightning:free",
            "google/gemma-4-26b-a4b-it:free",
            "openrouter/free",
        ),
        env_var="OPENROUTER_API_KEY",
        extra_headers=(
            ("HTTP-Referer", "https://github.com/SyedRafidulcoder/pocketcode"),
            ("X-Title", "PocketCode"),
        ),
        free_models=(
            "z-ai/glm-5.3:free",
            "recursive/flint-v1.1:free",
            "nvidia/nemotron-3-ultra-550b-a55b:free",
            "nvidia/nemotron-3.5-super-vl:free",
            "nvidia/nemotron-3.5-lightning:free",
            "google/gemma-4-26b-a4b-it:free",
            "openrouter/free",
        ),
    ),
    "openai": ProviderPreset(
        name="openai",
        label="OpenAI",
        protocol="openai",
        base_url="https://api.openai.com/v1",
        default_model="gpt-6.2-sol",
        suggested_models=(
            "gpt-6.2-sol",
            "gpt-6-luna",
            "gpt-6.3-astra",
        ),
        env_var="OPENAI_API_KEY",
    ),
    "gemini": ProviderPreset(
        name="gemini",
        label="Google Gemini",
        protocol="openai",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-4-hydrogen",
        suggested_models=(
            "gemini-4-hydrogen",
            "gemini-helium",
            "gemini-3.5-flash-lite",
        ),
        env_var="GEMINI_API_KEY",
        free_models=(
            "gemini-4-hydrogen",
            "gemini-helium",
            "gemini-3.5-flash-lite",
        ),
    ),
    "deepseek": ProviderPreset(
        name="deepseek",
        label="DeepSeek",
        protocol="openai",
        base_url="https://api.deepseek.com/v1",
        default_model="deepseek-flash",
        suggested_models=(
            "deepseek-flash",
            "deepseek-v4-pro",
        ),
        env_var="DEEPSEEK_API_KEY",
    ),
    "groq": ProviderPreset(
        name="groq",
        label="Groq (fast inference)",
        protocol="openai",
        base_url="https://api.groq.com/openai/v1",
        default_model="openai/gpt-oss-120b",
        suggested_models=(
            "openai/gpt-oss-120b",
            "qwen/qwen3.8-27b",
            "openai/gpt-oss-20b",
        ),
        env_var="GROQ_API_KEY",
        free_models=(
            "openai/gpt-oss-120b",
            "qwen/qwen3.8-27b",
            "openai/gpt-oss-20b",
        ),
    ),
    "ollama": ProviderPreset(
        name="ollama",
        label="Ollama / Local",
        protocol="openai",
        base_url="http://127.0.0.1:11434/v1",
        default_model="qwen3.5:9b",
        suggested_models=(
            "qwen3.5:9b",
            "gemma4:e4b",
            "qwen3-coder:30b",
            "qwen4:35b-a3b",
        ),
        env_var="OLLAMA_API_KEY",
        requires_key=False,
        free_models=(
            "qwen3.5:9b",
            "gemma4:e4b",
            "qwen3-coder:30b",
            "qwen4:35b-a3b",
        ),
    ),
    "custom": ProviderPreset(
        name="custom",
        label="Custom OpenAI-compatible",
        protocol="openai",
        base_url="http://127.0.0.1:8000/v1",
        default_model="default",
        suggested_models=(),
        env_var="POCKETCODE_API_KEY",
        requires_key=False,
    ),
}

# Approximate pricing in USD per 1M tokens (input, output). Users can override in config.
DEFAULT_PRICING: Dict[str, Tuple[float, float]] = {
    "claude-sonnet-5-6": (2.00, 10.00),
    "claude-opus-5-6": (4.00, 20.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-4-5": (3.00, 15.00),
    "claude-sonnet-4": (3.00, 15.00),
    "claude-opus-4-5": (5.00, 25.00),
    "claude-opus-4": (15.00, 75.00),
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-3-5-sonnet": (3.00, 15.00),
    "claude-3-5-haiku": (0.80, 4.00),
    "gpt-6.3-astra": (8.00, 40.00),
    "gpt-6.2-sol": (2.00, 10.00),
    "gpt-6-luna": (0.10, 0.50),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "o4-mini": (1.10, 4.40),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-helium": (1.50, 7.50),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.5-flash": (0.30, 2.50),
    "deepseek-flash": (0.30, 1.20),
    "deepseek-v4-pro": (1.32, 3.96),
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    "gpt-oss-120b": (0.33, 0.71),
    "gpt-oss-20b": (0.17, 0.36),
    "qwen3.8-27b": (0.80, 4.00),
    "llama-3.3-70b-versatile": (0.59, 0.79),
}


def is_termux() -> bool:
    """Detect whether running inside Termux on Android."""
    if os.environ.get("TERMUX_VERSION"):
        return True
    prefix = os.environ.get("PREFIX", "")
    return "/com.termux/" in prefix or Path("/data/data/com.termux/files/usr").exists()


def config_dir() -> Path:
    """Return config directory following XDG conventions."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "pocketcode"
    return Path.home() / ".config" / "pocketcode"


def config_path() -> Path:
    return config_dir() / "config.json"


def sessions_dir() -> Path:
    return config_dir() / "sessions"


def history_path() -> Path:
    return config_dir() / "input_history"


VALID_MODES: Tuple[str, ...] = ("ask", "auto", "yolo", "plan", "task")
VALID_EFFORTS: Tuple[str, ...] = ("none", "low", "medium", "high", "default")


@dataclass
class Config:
    provider: str = "anthropic"
    model: str = "claude-sonnet-5-6"
    api_keys: Dict[str, str] = field(default_factory=dict)
    base_urls: Dict[str, str] = field(default_factory=dict)
    mode: str = "ask"  # "ask", "auto", "yolo", "plan", "task"
    max_tokens: int = 4096
    max_steps: int = 25
    stream: bool = True
    notify_on_done: bool = False  # uses termux-notification if available
    reasoning_effort: str = "low"  # "none", "low", "medium", "high", "default"
    persistent: bool = False  # auto-save after each step/turn and auto-resume workspace session
    request_timeout: int = 60
    temperature: Optional[float] = None
    pricing: Dict[str, List[float]] = field(default_factory=dict)

    def preset(self, provider_name: Optional[str] = None) -> ProviderPreset:
        name = (provider_name or self.provider).lower()
        return PROVIDERS.get(name, PROVIDERS["custom"])

    def resolve_base_url(self, provider_name: Optional[str] = None) -> str:
        name = (provider_name or self.provider).lower()
        env_override = os.environ.get("POCKETCODE_BASE_URL")
        if env_override and provider_name is None:
            return env_override.rstrip("/")
        if name in self.base_urls and self.base_urls[name]:
            return self.base_urls[name].rstrip("/")
        return self.preset(name).base_url.rstrip("/")

    def resolve_api_key(self, provider_name: Optional[str] = None) -> Optional[str]:
        name = (provider_name or self.provider).lower()
        preset = self.preset(name)

        # Explicit global override takes priority when resolving active provider
        if provider_name is None and os.environ.get("POCKETCODE_API_KEY"):
            return os.environ["POCKETCODE_API_KEY"].strip()

        env_val = os.environ.get(preset.env_var)
        if env_val:
            return env_val.strip()

        stored = self.api_keys.get(name)
        if stored:
            return stored.strip()

        return None

    def key_source(self, provider_name: Optional[str] = None) -> str:
        name = (provider_name or self.provider).lower()
        preset = self.preset(name)
        if provider_name is None and os.environ.get("POCKETCODE_API_KEY"):
            return "env:POCKETCODE_API_KEY"
        if os.environ.get(preset.env_var):
            return f"env:{preset.env_var}"
        if self.api_keys.get(name):
            return "config"
        return "none"

    def estimate_cost(self, model: str, input_tokens: int, output_tokens: int) -> Optional[float]:
        # Exact match in user overrides
        if model in self.pricing and len(self.pricing[model]) == 2:
            inp, out = self.pricing[model]
            return (input_tokens * inp + output_tokens * out) / 1_000_000.0
        # Substring / prefix match against defaults (strips provider prefixes like anthropic/)
        bare = model.split("/")[-1].lower()
        if model.lower() == "openrouter/free" or bare.endswith(":free"):
            return 0.0
        for key, (inp, out) in DEFAULT_PRICING.items():
            if bare == key or bare.startswith(key):
                return (input_tokens * inp + output_tokens * out) / 1_000_000.0
        return None

    def save(self, path: Optional[Path] = None) -> Path:
        import tempfile

        target = path or config_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(self)
        # Write atomically with a unique temp file then restrict permissions since API keys live here.
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
        tmp = Path(tmp_name)
        try:
            try:
                os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(payload, indent=2) + "\n")
            tmp.replace(target)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        try:
            os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        return target


def load_config(path: Optional[Path] = None) -> Config:
    target = path or config_path()
    cfg = Config()
    if target.exists():
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.provider = str(data.get("provider", cfg.provider)).lower()
                cfg.model = str(data.get("model", cfg.model))
                if isinstance(data.get("api_keys"), dict):
                    cfg.api_keys = {str(k).lower(): str(v) for k, v in data["api_keys"].items() if v}
                if isinstance(data.get("base_urls"), dict):
                    cfg.base_urls = {str(k).lower(): str(v) for k, v in data["base_urls"].items() if v}
                mode = str(data.get("mode", cfg.mode)).lower()
                if mode in VALID_MODES:
                    cfg.mode = mode
                if isinstance(data.get("max_tokens"), int) and data["max_tokens"] > 0:
                    cfg.max_tokens = data["max_tokens"]
                if isinstance(data.get("max_steps"), int) and data["max_steps"] > 0:
                    cfg.max_steps = data["max_steps"]
                if isinstance(data.get("stream"), bool):
                    cfg.stream = data["stream"]
                if isinstance(data.get("notify_on_done"), bool):
                    cfg.notify_on_done = data["notify_on_done"]
                effort = str(data.get("reasoning_effort", cfg.reasoning_effort)).lower()
                if effort in VALID_EFFORTS:
                    cfg.reasoning_effort = effort
                if isinstance(data.get("persistent"), bool):
                    cfg.persistent = data["persistent"]
                if isinstance(data.get("request_timeout"), int) and data["request_timeout"] > 0:
                    cfg.request_timeout = data["request_timeout"]
                if isinstance(data.get("temperature"), (int, float)):
                    cfg.temperature = float(data["temperature"])
                if isinstance(data.get("pricing"), dict):
                    cfg.pricing = data["pricing"]
        except (OSError, json.JSONDecodeError):
            pass

    # If no config file yet, auto-detect provider from available environment keys.
    if not target.exists():
        for name in ("anthropic", "openrouter", "openai", "gemini", "deepseek", "groq"):
            if os.environ.get(PROVIDERS[name].env_var):
                cfg.provider = name
                cfg.model = PROVIDERS[name].default_model
                break

    if os.environ.get("POCKETCODE_PROVIDER"):
        p = os.environ["POCKETCODE_PROVIDER"].strip().lower()
        if p in PROVIDERS:
            cfg.provider = p
            if not os.environ.get("POCKETCODE_MODEL") and not target.exists():
                cfg.model = PROVIDERS[p].default_model
    if os.environ.get("POCKETCODE_MODEL"):
        cfg.model = os.environ["POCKETCODE_MODEL"].strip()
    if os.environ.get("POCKETCODE_REASONING_EFFORT"):
        eff = os.environ["POCKETCODE_REASONING_EFFORT"].strip().lower()
        if eff in VALID_EFFORTS:
            cfg.reasoning_effort = eff

    return cfg
