"""Free-tier LLM clients (stdlib only) with failover, spacing and hard daily request caps.

Providers: gemini, groq, mistral, cerebras, openrouter, custom (any OpenAI-compatible: CUSTOM_API_KEY/CUSTOM_BASE_URL/CUSTOM_MODEL).
Keys come from the environment only (never from the repository or logs):
  GEMINI_API_KEY (+ optional GEMINI_MODELS="gemini-3-flash-preview,gemini-flash-latest", GEMINI_DAILY_CAP, GEMINI_MIN_INTERVAL)
  GROQ_API_KEY, OPENROUTER_API_KEY, MISTRAL_API_KEY (OpenAI-compatible; optional *_MODEL, *_DAILY_CAP)
Only PUBLIC problem statements and Lean code are ever sent.  The caps keep usage inside free tiers;
if a provider starts charging, it is the account's billing setting, not this code, that decides - keep billing disabled.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from datetime import date


class LLMError(Exception):
    pass


class LLMBudget(LLMError):
    """Daily request cap reached for every configured provider."""


class Usage:
    """Per-day request and token counters, one entry per provider/model name (file-backed)."""

    def __init__(self, path):
        self.path = path

    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
        except Exception:  # noqa: BLE001
            d = {}
        if d.get("date") != str(date.today()):
            d = {"date": str(date.today()), "counts": {}, "tokens": {}}
        d.setdefault("tokens", {})
        return d

    def _save(self, d):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        with open(self.path, "w") as f:
            json.dump(d, f)

    def count(self, name):
        return self._load()["counts"].get(name, 0)

    def tokens(self, name):
        return self._load()["tokens"].get(name, 0)

    def reserve(self, name, cap, tpd=0):
        d = self._load()
        if d["counts"].get(name, 0) >= cap:
            raise LLMBudget(f"{name}: daily request cap {cap} reached")
        if tpd and d["tokens"].get(name, 0) >= tpd:
            raise LLMBudget(f"{name}: daily token cap {tpd} reached")
        d["counts"][name] = d["counts"].get(name, 0) + 1
        self._save(d)

    def refund(self, name):
        """A request that never reached the model (5xx, network error) must not use up the daily allowance."""
        d = self._load()
        if 0 < d["counts"].get(name, 0) < 10 ** 8:
            d["counts"][name] -= 1
            self._save(d)

    def exhaust(self, name):
        """The provider itself reported a daily limit: treat this model as used up until tomorrow."""
        d = self._load()
        d["counts"][name] = 10 ** 9
        self._save(d)

    def add_tokens(self, name, n):
        if n:
            d = self._load()
            d["tokens"][name] = d["tokens"].get(name, 0) + int(n)
            self._save(d)


UA = {"User-Agent": "rsi-solutions/0.2 (research agent; +https://github.com/chnetinc77/RSISolutions)"}   # some providers' firewalls reject Python's default agent (HTTP 403)


def _is_daily_limit(raw: str) -> bool:
    low = raw.lower().replace("_", " ")
    return any(k in low for k in ("per day", "perday", "daily", "(tpd)", "(rpd)"))


def _post(url, payload, headers, timeout=120):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json", **UA, **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


class GeminiClient:
    name = "gemini"

    def __init__(self, key, usage, models=None, base=None, cap=200, min_interval=6.0, name=None, tpd=0, tpm=0, max_out=8192):
        self.key, self.usage, self.cap, self.min_interval = key, usage, cap, min_interval
        self.name, self.tpd, self.tpm, self.max_out, self._next_ok = name or "gemini", tpd, tpm, max_out, 0.0
        self.models = models or ["gemini-3-flash-preview", "gemini-flash-latest", "gemini-3.1-flash-lite-preview"]
        self.base = (base or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        self._last = 0.0

    def complete(self, prompt, system=None, temperature=0.4, max_tokens=8192):
        last_err = None
        for model in self.models:
            for attempt in range(3):
                self.usage.reserve(self.name, self.cap, self.tpd)
                wait = max(self.min_interval - (time.time() - self._last), self._next_ok - time.time())
                if wait > 0:
                    time.sleep(wait)
                self._last = time.time()
                text_in = (f"{system}\n\n{prompt}" if system and "gemma" in model.lower() else prompt)   # Gemma models take no system instruction
                body = {"contents": [{"role": "user", "parts": [{"text": text_in}]}],
                        "generationConfig": {"temperature": temperature, "maxOutputTokens": min(max_tokens, self.max_out)}}
                if system and "gemma" not in model.lower():
                    body["systemInstruction"] = {"parts": [{"text": system}]}
                try:
                    out = _post(f"{self.base}/models/{model}:generateContent", body, {"x-goog-api-key": self.key})
                except urllib.error.HTTPError as e:
                    raw = ""
                    try:
                        raw = e.read().decode()
                        detail = json.loads(raw).get("error", {}).get("message", "")[:160]
                    except Exception:  # noqa: BLE001
                        detail = ""
                    last_err = f"HTTP {e.code} {detail}".strip()
                    if e.code == 429 and _is_daily_limit(raw):
                        self.usage.exhaust(self.name)
                        raise LLMBudget(f"{self.name}: provider reports its daily limit is reached") from None
                    if e.code in (429, 500, 502, 503, 504):      # rate limit / temporary overload: back off and retry
                        if e.code != 429:
                            self.usage.refund(self.name)
                        time.sleep(min(60, 10 * (attempt + 1)))
                        continue
                    if e.code in (400, 404):
                        break                                    # model name unavailable -> next model
                    raise LLMError(f"gemini {last_err}") from None
                except Exception as e:  # noqa: BLE001
                    last_err = type(e).__name__
                    self.usage.refund(self.name)
                    time.sleep(5)
                    continue
                used = int((out.get("usageMetadata") or {}).get("totalTokenCount") or 0)
                self.usage.add_tokens(self.name, used)
                if self.tpm and used:
                    self._next_ok = time.time() + 60.0 * used / self.tpm
                parts = (((out.get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
                text = "".join(p.get("text", "") for p in parts)
                if text.strip():
                    return text
                last_err = "empty response"
        raise LLMError(f"gemini failed ({last_err})")

    def ready_in(self):
        now = time.time()
        return max(0.0, self.min_interval - (now - self._last), self._next_ok - now)

    def list_models(self):
        req = urllib.request.Request(f"{self.base}/models?pageSize=200", headers={**UA, "x-goog-api-key": self.key})
        with urllib.request.urlopen(req, timeout=60) as r:
            return [m["name"].split("/")[-1] for m in json.loads(r.read().decode()).get("models", [])]


class OpenAICompatClient:
    def __init__(self, name, key, base, model, usage, cap=200, min_interval=3.0, tpd=0, tpm=0, max_out=8192):
        self.name, self.key, self.base, self.model, self.usage, self.cap, self.min_interval = name, key, base.rstrip("/"), model, usage, cap, min_interval
        self.tpd, self.tpm, self.max_out, self._next_ok = tpd, tpm, max_out, 0.0
        self._last = 0.0

    def complete(self, prompt, system=None, temperature=0.4, max_tokens=8192):
        last_err = "no attempt"
        for attempt in range(3):
            self.usage.reserve(self.name, self.cap, self.tpd)
            wait = max(self.min_interval - (time.time() - self._last), self._next_ok - time.time())
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
            msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
            try:
                out = _post(f"{self.base}/chat/completions", {"model": self.model, "messages": msgs, "temperature": temperature, "max_tokens": min(max_tokens, self.max_out)},
                            {"Authorization": f"Bearer {self.key}"})
            except urllib.error.HTTPError as e:
                raw = ""
                try:
                    raw = e.read().decode()
                    detail = json.loads(raw).get("error", {}).get("message", "")[:140]
                except Exception:  # noqa: BLE001
                    detail = ""
                last_err = f"HTTP {e.code} {detail}".strip()
                if e.code == 429 and _is_daily_limit(raw):
                    self.usage.exhaust(self.name)
                    raise LLMBudget(f"{self.name}: provider reports its daily limit is reached") from None
                if e.code in (429, 500, 502, 503, 504):
                    if e.code != 429:
                        self.usage.refund(self.name)
                    time.sleep(min(60, 10 * (attempt + 1)))
                    continue
                raise LLMError(f"{self.name} {last_err}") from None
            except Exception as e:  # noqa: BLE001
                last_err = type(e).__name__
                self.usage.refund(self.name)
                time.sleep(5)
                continue
            used = int((out.get("usage") or {}).get("total_tokens") or 0)
            self.usage.add_tokens(self.name, used)
            if self.tpm and used:
                self._next_ok = time.time() + 60.0 * used / self.tpm
            text = ((out.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            if text.strip():
                return text
            last_err = "empty reply (a reasoning model may need a larger max_tokens)"
            break                                           # retrying the same request will not help
        raise LLMError(f"{self.name} failed ({last_err})")


def _ready_in(self):
    now = time.time()
    return max(0.0, self.min_interval - (now - self._last), self._next_ok - now)


OpenAICompatClient.ready_in = _ready_in


def _list_openai_models(self):
    req = urllib.request.Request(f"{self.base}/models", headers={**UA, "Authorization": f"Bearer {self.key}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return [m.get("id", "") for m in json.loads(r.read().decode()).get("data", [])]


OpenAICompatClient.list_models = _list_openai_models


class FailoverLLM:
    """Tries providers in order. A provider that errors is skipped for `cooldown` seconds; one that hit its
    daily cap is skipped until the cap resets (the cap check is cheap and happens before any request)."""

    def __init__(self, clients, cooldown=600):
        self.clients, self.cooldown, self.down = clients, cooldown, {}

    @property
    def available(self):
        return bool(self.clients)

    def complete(self, prompt, system=None, temperature=0.4, max_tokens=8192):
        if not self.clients:
            raise LLMError("no LLM provider configured (set GEMINI_API_KEY)")
        now = time.time()
        key = lambda c: getattr(c, "name", id(c))  # noqa: E731
        order = [c for c in self.clients if self.down.get(key(c), 0) <= now]
        if not order:                                   # everyone is cooling down: retry the one that recovers first
            order = sorted(self.clients, key=lambda c: self.down.get(key(c), 0))[:1]
        rdy = lambda c: getattr(c, "ready_in", lambda: 0.0)()  # noqa: E731
        order = [c for c in order if rdy(c) <= 0] + [c for c in order if rdy(c) > 0]   # a model that is pausing is tried last
        budget_hits, last = 0, None
        for c in order:
            try:
                return c.complete(prompt, system, temperature, max_tokens)
            except LLMBudget as e:
                budget_hits += 1
                last = e
            except LLMError as e:
                self.down[key(c)] = time.time() + self.cooldown
                last = e
        if budget_hits == len(self.clients):
            raise LLMBudget("all providers reached their daily cap")
        raise LLMError(str(last))


def _build_legacy(usage_path=None):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    usage = Usage(usage_path or os.path.join(root, "memory", "llm_usage.json"))
    clients = []
    order = [x.strip() for x in os.environ.get("RSI_LLM_PROVIDERS", "gemini,groq,mistral,cerebras,openrouter,custom").split(",") if x.strip()]
    for p in order:
        key = os.environ.get(f"{p.upper()}_API_KEY")
        if not key:
            continue
        cap = int(os.environ.get(f"{p.upper()}_DAILY_CAP", "200"))
        if p == "gemini":
            models = [m.strip() for m in os.environ.get("GEMINI_MODELS", "gemini-3-flash-preview,gemini-flash-latest,gemini-3.1-flash-lite-preview").split(",") if m.strip()]
            clients.append(GeminiClient(key, usage, models, os.environ.get("GEMINI_BASE_URL"), cap, float(os.environ.get("GEMINI_MIN_INTERVAL", "6"))))
        else:
            defaults = {"groq": ("https://api.groq.com/openai/v1", "openai/gpt-oss-120b"),
                        "openrouter": ("https://openrouter.ai/api/v1", "openrouter/free"),
                        "mistral": ("https://api.mistral.ai/v1", "mistral-small-latest"),
                        "cerebras": ("https://api.cerebras.ai/v1", "gpt-oss-120b"),
                        "custom": (os.environ.get("CUSTOM_BASE_URL", ""), os.environ.get("CUSTOM_MODEL", ""))}
            if p in defaults and defaults[p][0] and defaults[p][1]:
                clients.append(OpenAICompatClient(p, key, os.environ.get(f"{p.upper()}_BASE_URL", defaults[p][0]),
                                                  os.environ.get(f"{p.upper()}_MODEL", defaults[p][1]), usage, cap))
    return FailoverLLM(clients)


_BASES = {"groq": "https://api.groq.com/openai/v1", "openrouter": "https://openrouter.ai/api/v1",
          "mistral": "https://api.mistral.ai/v1", "cerebras": "https://api.cerebras.ai/v1"}


def _build_from_config(path, usage_path=None):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    usage = Usage(usage_path or os.path.join(root, "memory", "llm_usage.json"))
    with open(path) as f:
        models = json.load(f)["models"]
    clients = []
    for m in models:
        prov = m["provider"].lower()
        key = os.environ.get(f"{prov.upper()}_API_KEY")
        if not key:
            continue
        name = f"{prov}:{m['model']}"
        kw = dict(tpd=int(m.get("tpd", 0)), tpm=int(m.get("tpm", 0)), max_out=int(m.get("max_out", 8192)))
        if prov == "gemini":
            clients.append(GeminiClient(key, usage, [m["model"]], os.environ.get("GEMINI_BASE_URL"), int(m.get("rpd", 200)),
                                        float(m.get("min_interval", 6)), name=name, **kw))
        else:
            base = os.environ.get(f"{prov.upper()}_BASE_URL") or _BASES.get(prov, "")
            if base:
                clients.append(OpenAICompatClient(name, key, base, m["model"], usage, int(m.get("rpd", 200)), float(m.get("min_interval", 3)), **kw))
    return FailoverLLM(clients)


def build_llm_from_env(usage_path=None):
    """Models, limits and order come from config/llm_models.json (override: RSI_MODELS_FILE; 'none' = legacy env mode)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.environ.get("RSI_MODELS_FILE", os.path.join(root, "config", "llm_models.json"))
    if path != "none" and os.path.isfile(path):
        return _build_from_config(path, usage_path)
    return _build_legacy(usage_path)


class MockLLM:
    """Test double: returns queued responses."""
    available = True

    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def complete(self, prompt, system=None, temperature=0.4, max_tokens=8192):
        self.calls.append(prompt)
        if not self.responses:
            raise LLMError("mock exhausted")
        return self.responses.pop(0)
