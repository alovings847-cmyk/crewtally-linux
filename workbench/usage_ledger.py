"""Only test-receipt normalization, not a provider transport or a billing integration."""
import hashlib,json
from dataclasses import asdict
from decimal import Decimal
from providers import response_metadata,safe_label,Profile,ProviderError

QA_SCOPE = "local-simulator:loopback:openai-responses"

def qa_call_id(value):
    if not safe_label(value) or not value.startswith("qa-local-"):
        raise ValueError("测试回执没有本机测试标识")
    return value

def canonical(x):
    return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(',',':'))

def qa_receipt(frame):
    # A known controlled local fixture can exercise normalization. Accept no actual charges or price claims.
    if not isinstance(frame,dict) or set(frame)!={'headers','body'} or not isinstance(frame['headers'],dict):
        raise ValueError('无效测试回执')
    try:
        reference,usage=response_metadata(Profile('openai','workbench-qa-fixture','unused'),frame['headers'],frame['body'])
    except ProviderError as e:
        raise ValueError('测试回执无法解析: '+e.category) from None
    reference=qa_call_id(reference)
    u=asdict(usage)
    available=any(x is not None for x in u.values())
    complete=u['input_tokens'] is not None and u['output_tokens'] is not None
    estimate=None
    if complete:
        # Deliberately fictional rates, not a copy of any supplier tariff.
        unit=(Decimal(2)*u['input_tokens']+Decimal(5)*u['output_tokens'])/Decimal(1_000_000)
        estimate={'amount':format(unit,'f'),'currency':'USD','source':'simulated_rate_card',
                  'rate_card':{'per_tokens':1000000,'input_usd':'2','output_usd':'5'}}
    return {
        'source':'local_simulator','schema':'openai-responses-decoder','receipt_id':reference,
        'usage_status':'reported' if complete else 'partial' if available else 'not_returned',
        'usage':u,'estimate':estimate,'actual_billed_amount':None,
        'receipt_sha256':hashlib.sha256(canonical(frame).encode()).hexdigest(),
    }
