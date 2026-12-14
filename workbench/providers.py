"""Text provider boundary. Explicit profiles, fixed capability and no automatic retry."""
import json, re, socket, urllib.error, urllib.request
from dataclasses import dataclass
from typing import Mapping

class ProviderError(Exception):
    def __init__(self, category, *, http_status=None, reference=None):
        super().__init__(category)
        self.category, self.http_status, self.reference = category, http_status, reference

@dataclass(frozen=True)
class Preset:
    base_url: str
    protocol: str
    source: str

PRESETS = {
    "openai": Preset("https://api.openai.com/v1","openai-responses","https://platform.openai.com/docs/api-reference/responses/create"),
    "deepseek": Preset("https://api.deepseek.com","openai-completions","https://api-docs.deepseek.com/api/create-chat-completion/"),
    "glm": Preset("https://open.bigmodel.cn/api/paas/v4","openai-completions","https://docs.bigmodel.cn/cn/best-practice/case/ai-search-engine"),
    "minimax": Preset("https://api.minimax.io/v1","openai-completions","https://platform.minimax.io/docs/api-reference/text-openai-api"),
    "claude": Preset("https://api.anthropic.com/v1","anthropic-messages","https://platform.claude.com/docs/en/api/messages/create"),
    "gemini": Preset("https://generativelanguage.googleapis.com/v1beta","google-generative-ai","https://ai.google.dev/api/generate-content"),
    "qwen": Preset("https://dashscope.aliyuncs.com/compatible-mode/v1","openai-completions","https://help.aliyun.com/en/model-studio/base-url"),
    "kimi": Preset("https://api.moonshot.cn/v1","openai-completions","https://platform.kimi.com/docs/api/chat"),
    "doubao": Preset("https://ark.cn-beijing.volces.com/api/v3","openai-completions","https://docs.volcengine.com/docs/ark/chat-api?lang=en"),
}

@dataclass(frozen=True)
class Profile:
    preset: str
    model: str
    credential_env: str
    qwen_workspace_host: str | None = None

@dataclass(frozen=True)
class Usage:
    input_tokens: int | None
    output_tokens: int | None
    reported_total_tokens: int | None
    cached_input_tokens: int | None = None
    cache_write_input_tokens: int | None = None
    reasoning_tokens: int | None = None

@dataclass(frozen=True)
class Result:
    provider: str
    requested_model: str
    served_model: str | None
    request_id: str | None
    text: str
    status: str
    usage: Usage

def require(ok, category):
    if not ok:
        raise ProviderError(category)

def safe_label(x):
    return x if isinstance(x,str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,200}",x) else None

def integer(v):
    return v if type(v) is int and v >= 0 else None

def make_request(profile, env: Mapping[str,str], system, turns, max_tokens, capability="text"):
    require(capability == "text","capability_not_implemented")
    require(profile.preset in PRESETS,"unsupported_provider")
    require(bool(safe_label(profile.model)) and "/" not in profile.model,"invalid_model_id")
    require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*",profile.credential_env),"invalid_credential_reference")
    key=env.get(profile.credential_env)
    require(isinstance(key,str) and 0<len(key)<=4096 and all(32<ord(c)<127 for c in key),"missing_or_invalid_credential")
    require(isinstance(system,str) and type(max_tokens) is int and 1<=max_tokens<=32768,"invalid_prompt_or_cap")
    require(isinstance(turns,list) and bool(turns) and len(turns)<=120,"invalid_messages")
    require(all(isinstance(m,dict) and set(m)=={"role","content"} and m["role"] in ("user","assistant") and isinstance(m["content"],str) and bool(m["content"]) for m in turns),"invalid_messages")
    require(sum(len(m["content"]) for m in turns)+len(system)<=256000,"prompt_too_large")
    require(turns[0]["role"]=="user" and turns[-1]["role"]=="user","invalid_conversation_order")
    preset=PRESETS[profile.preset]
    base=preset.base_url
    if profile.qwen_workspace_host is not None:
        require(profile.preset=="qwen" and bool(re.fullmatch(r"[a-z0-9-]{3,100}\.(?:cn-beijing|cn-hongkong|ap-southeast-1)\.maas\.aliyuncs\.com",profile.qwen_workspace_host)),"invalid_qwen_workspace_host")
        base=f"https://{profile.qwen_workspace_host}/compatible-mode/v1"
    auth={"Authorization":f"Bearer {key}"}
    core={"model":profile.model}
    prefix=[{"role":"system","content":system}] if system else []
    match preset.protocol:
        case "openai-responses":
            path="/responses"
            payload=core | {"input":turns,"max_output_tokens":max_tokens,"store":False}
            if system: payload["instructions"]=system
        case "openai-completions":
            path="/chat/completions"
            payload=core | {"messages":prefix+turns,"max_tokens":max_tokens,"stream":False}
        case "anthropic-messages":
            path="/messages"
            auth={"x-api-key":key,"anthropic-version":"2023-06-01"}
            payload=core | {"messages":turns,"max_tokens":max_tokens,"stream":False}
            if system: payload["system"]=system
        case "google-generative-ai":
            path=f"/models/{profile.model}:generateContent"
            auth={"x-goog-api-key":key}
            payload={"contents":[{"role":"model" if m["role"]=="assistant" else "user","parts":[{"text":m["content"]}]} for m in turns],
                     "generationConfig":{"maxOutputTokens":max_tokens}}
            if system: payload["systemInstruction"]={"parts":[{"text":system}]}
        case _:
            raise ProviderError("unsupported_protocol")
    if profile.preset=="deepseek":payload["thinking"]={"type":"disabled"}
    return urllib.request.Request(base+path, data=json.dumps(payload,ensure_ascii=False).encode(), headers=auth|{"Content-Type":"application/json"}, method="POST")

class StopRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

def transport(req, timeout, *, use_proxy=True, provider=None):
    proxy=[] if use_proxy else [urllib.request.ProxyHandler({})]
    opener=urllib.request.build_opener(*proxy,StopRedirect())
    response_started=False
    try:
        with opener.open(req,timeout=timeout) as resp:
            response_started=True
            raw=resp.read(2_000_001)
            headers={k.lower():v for k,v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        with exc:
            code=exc.code
            ref=safe_label(exc.headers.get("x-request-id") or exc.headers.get("request-id"))
            quota=None
            if code==429 and provider=="openai":
                # Parse only known error codes. Never retain free-form provider error bodies.
                try:
                    detail=json.loads(exc.read(8192))
                    error=detail.get("error",{}) if isinstance(detail,dict) else {}
                    quota=error.get("code") if isinstance(error,dict) else None
                except (OSError,ValueError):pass
        category=("redirect_refused" if 300<=code<400 else "authentication_or_access" if code in (401,403)
                  else "provider_quota" if code==402 or quota in ("insufficient_quota","billing_hard_limit_reached",
                           "api_key_spend_limit_exceeded","credit_balance_exhausted")
                  else "rate_limited" if code==429 else "upstream_uncertain" if code>=500 or code==408 else "request_rejected")
        raise ProviderError(category,http_status=code,reference=ref) from None
    except OSError as exc:
        cause=exc.reason if isinstance(exc,urllib.error.URLError) else exc
        if not use_proxy and not response_started and isinstance(cause,socket.gaierror):
            raise ProviderError("dns_resolution_failed_not_sent") from None
        raise ProviderError("transport_outcome_unknown_no_auto_retry") from None
    require(len(raw)<=2_000_000,"response_too_large")
    try:
        body=json.loads(raw)
    except (ValueError,UnicodeError):
        raise ProviderError("invalid_provider_json") from None
    return headers, body

def response_metadata(profile, headers, payload):
    # A provider can report usage even when there is no usable answer.
    require(isinstance(payload,dict),"invalid_provider_payload")
    obj=lambda v:v if isinstance(v,dict) else {}
    reference=safe_label(headers.get("x-request-id") or headers.get("request-id") or payload.get("id"))
    protocol="openai-completions" if profile.preset=="loopback" else PRESETS[profile.preset].protocol
    usage=obj(payload.get("usage"))
    if protocol=="openai-responses":
        numbers=Usage(integer(usage.get("input_tokens")),integer(usage.get("output_tokens")),integer(usage.get("total_tokens")),
                      integer(obj(usage.get("input_tokens_details")).get("cached_tokens")),
                      reasoning_tokens=integer(obj(usage.get("output_tokens_details")).get("reasoning_tokens")))
    elif protocol=="anthropic-messages":
        numbers=Usage(integer(usage.get("input_tokens")),integer(usage.get("output_tokens")),None,
                      integer(usage.get("cache_read_input_tokens")),integer(usage.get("cache_creation_input_tokens")))
    elif protocol=="google-generative-ai":
        usage=obj(payload.get("usageMetadata"))
        numbers=Usage(integer(usage.get("promptTokenCount")),integer(usage.get("candidatesTokenCount")),
                      integer(usage.get("totalTokenCount")),integer(usage.get("cachedContentTokenCount")),
                      reasoning_tokens=integer(usage.get("thoughtsTokenCount")))
    else:
        cache=obj(usage.get("prompt_tokens_details")).get("cached_tokens")
        if profile.preset=="deepseek" and cache is None:
            cache=usage.get("prompt_cache_hit_tokens")
        numbers=Usage(integer(usage.get("prompt_tokens")),integer(usage.get("completion_tokens")),
                      integer(usage.get("total_tokens")),integer(cache),
                      reasoning_tokens=integer(obj(usage.get("completion_tokens_details")).get("reasoning_tokens")))
    return reference,numbers

def decode(profile, headers, payload):
    reference,numbers=response_metadata(profile,headers,payload)
    require(not payload.get("error"),"provider_returned_error")
    base_resp=payload.get("base_resp")
    if isinstance(base_resp,dict):
        require(base_resp.get("status_code") in (0,None),"provider_returned_error")
    protocol="openai-completions" if profile.preset=="loopback" else PRESETS[profile.preset].protocol
    try:
        if protocol=="openai-responses":
            text="".join(p["text"] for item in payload["output"] if item["type"]=="message"
                         for p in item["content"] if p["type"]=="output_text")
            status="complete" if payload["status"]=="completed" else "incomplete"
        elif protocol=="anthropic-messages":
            text="".join(x["text"] for x in payload["content"] if x["type"]=="text")
            status="complete" if payload["stop_reason"] in ("end_turn","stop_sequence") else "incomplete"
        elif protocol=="google-generative-ai":
            require(not (payload.get("promptFeedback") or {}).get("blockReason"),"provider_filtered")
            candidate=payload["candidates"][0]
            require(candidate.get("finishReason") not in ("SAFETY","RECITATION","BLOCKLIST","PROHIBITED_CONTENT","SPII"),"provider_filtered")
            text="".join(x.get("text","") for x in candidate["content"]["parts"] if not x.get("thought") and "text" in x)
            status="complete" if candidate["finishReason"]=="STOP" else "incomplete"
        else:
            choice=payload["choices"][0]
            require(choice.get("finish_reason")!="content_filter","provider_filtered")
            text=choice["message"]["content"]
            status="complete" if choice["finish_reason"]=="stop" else "incomplete"
    except (KeyError,IndexError,TypeError,AttributeError):
        raise ProviderError("invalid_provider_payload",reference=reference) from None
    require(isinstance(text,str) and bool(text.strip()),"no_text_returned")
    return Result(profile.preset,profile.model,safe_label(payload.get("model") or payload.get("modelVersion")),reference,text,status,numbers)

def invoke(profile, env, system, turns, max_tokens=1024, *, timeout=45, send=transport, capability="text"):
    req=make_request(profile,env,system,turns,max_tokens,capability)
    headers, payload=send(req,timeout)
    return decode(profile,{k.lower():v for k,v in headers.items()},payload)
