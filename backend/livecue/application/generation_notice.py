"""Closed user-facing notices; no provider body or exception text enters the UI."""
from ..providers.contracts import GenerationCause

CAUSE_NOTICES={
    GenerationCause.MODEL_HOLD:'근거가 부족해 생성을 보류했어요. 입력과 등록 경험을 확인해 주세요.',
    GenerationCause.INPUT_MISSING:'확인된 입력이나 경험 근거를 확인해 주세요.',
    GenerationCause.PROVIDER_REJECTED:'공급자가 생성 요청을 거부했어요. 설정을 확인한 뒤 다시 시도해 주세요.',
    GenerationCause.RATE_LIMITED:'공급자 요청이 잠시 제한됐어요. 잠시 뒤 다시 시도해 주세요.',
    GenerationCause.PROVIDER_UNAVAILABLE:'공급자가 잠시 응답하지 못했어요. 잠시 뒤 다시 시도해 주세요.',
    GenerationCause.PROVIDER_LIMIT:'공급자의 사용량 한도에 도달했어요. 한도 갱신 뒤 다시 시도해 주세요.',
    GenerationCause.REQUEST_TOO_LARGE:'요청이 너무 커요. 입력을 줄여 주세요.',
    GenerationCause.TRANSPORT:'공급자에 연결하지 못했어요. 연결 상태를 확인해 주세요.',
    GenerationCause.LOCAL_LIMIT:'이 앱의 사용량 상한에 도달했어요. 사용량 안내를 확인해 주세요.',
    GenerationCause.RESPONSE_TOO_LARGE:'공급자 응답이 너무 커서 사용하지 않았어요.',
    GenerationCause.INVALID_RESPONSE:'공급자 응답을 확인하지 못해 사용하지 않았어요.',
}


def generation_message(result):
    cause=getattr(result,'cause',None)
    if type(cause) is GenerationCause:return CAUSE_NOTICES[cause]
    return ('합성 결과가 준비됐습니다. 관련성과 근거를 검토하세요.' if result.status=='completed' else
            '합성 생성이 취소되거나 적용되지 않았습니다. 확인된 입력·경험 선택과 세션 상태를 확인하세요.')
