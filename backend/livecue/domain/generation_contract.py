"""Offline v2 contract PoC. No network, model execution, persistence or rubric oracle."""

from dataclasses import dataclass
import json
import re
from typing import Callable

VERSION = 2
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}\Z")
TAG = re.compile(r"[a-z][a-z0-9_:-]{0,63}\Z")
SECTIONS = {"situation", "task", "action", "result"}
LIMITATIONS = {"related_reference_missing", "insufficient_grounding", "missing_experience_facts"}


@dataclass(frozen=True)
class Fact:
    fact_id: str
    section: str
    start: int
    end: int
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class Source:
    source_id: str
    revision: int
    kind: str
    locator: str
    text: str
    final: bool = False
    review_required: bool = False
    user_confirmed: bool = False
    facts: tuple[Fact, ...] = ()


@dataclass(frozen=True)
class Request:
    request_id: str
    session_id: str
    config_revision: int
    context_revision: int
    mode: str
    instruction: str
    sources: tuple[Source, ...]
    difficulty: str = "none"
    question_confirmed: bool = False
    selection_confirmed: bool = False
    selected_experience_ids: tuple[str, ...] = ()
    required_tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class State:
    session_id: str
    config_revision: int
    context_revision: int
    cancelled: bool = False


@dataclass(frozen=True)
class Outcome:
    status: str
    reasons: tuple[str, ...]
    provider_called: bool = False
    card: dict | None = None


def integer(value):
    return type(value) is int and 0 < value <= 2**31 - 1


def identifier(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def text(value, maximum, empty=False):
    return (isinstance(value, str) and len(value) <= maximum and (empty or bool(value.strip()))
            and not any(0xD800 <= ord(c) <= 0xDFFF or (ord(c) < 32 and c not in "\r\n\t") for c in value))


def valid_request(request):
    if not isinstance(request, Request):
        return False
    if not (identifier(request.request_id) and identifier(request.session_id)
            and integer(request.config_revision) and integer(request.context_revision)
            and isinstance(request.mode, str) and request.mode in {"presentation", "interview"} and text(request.instruction, 1000)
            and type(request.sources) is tuple and len(request.sources) <= 16
            and isinstance(request.difficulty, str) and request.difficulty in {"easy", "medium", "hard", "none"}
            and type(request.selected_experience_ids) is tuple and type(request.required_tags) is tuple
            and len(request.selected_experience_ids) <= 4 and len(request.required_tags) <= 8
            and type(request.question_confirmed) is bool and type(request.selection_confirmed) is bool):
        return False
    if (not all(identifier(x) for x in request.selected_experience_ids)
            or len(set(request.selected_experience_ids)) != len(request.selected_experience_ids)
            or not all(isinstance(x, str) and TAG.fullmatch(x) for x in request.required_tags)):
        return False
    seen = set()
    total = 0
    for source in request.sources:
        if not (isinstance(source, Source) and identifier(source.source_id) and source.source_id not in seen
                and integer(source.revision) and isinstance(source.kind, str) and source.kind in {"transcript", "reference", "experience"}
                and text(source.locator, 200) and text(source.text, 2000) and type(source.facts) is tuple
                and len(source.facts) <= 16
                and all(type(x) is bool for x in [source.final, source.review_required, source.user_confirmed])):
            return False
        seen.add(source.source_id)
        total += len(source.text)
        fact_ids = set()
        if source.kind != "experience" and source.facts:
            return False
        for fact in source.facts:
            if not (isinstance(fact, Fact) and identifier(fact.fact_id) and fact.fact_id not in fact_ids
                    and isinstance(fact.section, str) and fact.section in SECTIONS and type(fact.start) is int and type(fact.end) is int
                    and 0 <= fact.start < fact.end <= len(source.text) and fact.end - fact.start <= 400
                    and source.text[fact.start:fact.end].strip() and type(fact.tags) is tuple
                    and len(fact.tags) <= 8 and all(isinstance(x, str) and TAG.fullmatch(x) for x in fact.tags)):
                return False
            fact_ids.add(fact.fact_id)
    return total <= 6000


def eligible_transcript(source):
    return source.kind == "transcript" and source.final and (not source.review_required or source.user_confirmed)


def prepare(request):
    """Trust metadata only from the application snapshot, never source text/model output."""
    if not valid_request(request):
        return Outcome("rejected", ("invalid_request",)), ()
    if request.mode == "presentation":
        if request.difficulty == "none" or request.selected_experience_ids or request.required_tags:
            return Outcome("rejected", ("mode_contract",)), ()
        speech = tuple(s for s in request.sources if eligible_transcript(s))
        if not speech:
            return Outcome("hold", ("no_confirmed_transcript",)), ()
        return None, speech + tuple(s for s in request.sources if s.kind == "reference")
    if request.difficulty != "none":
        return Outcome("rejected", ("mode_contract",)), ()
    if not request.question_confirmed:
        return Outcome("clarify", ("question_confirmation_required",)), ()
    if not request.selection_confirmed or not request.selected_experience_ids:
        return Outcome("clarify", ("experience_selection_required",)), ()
    sources = {s.source_id: s for s in request.sources if s.kind == "experience"}
    selected = []
    for source_id in request.selected_experience_ids:
        source = sources.get(source_id)
        if source is None:
            return Outcome("clarify", ("selected_experience_unavailable",)), ()
        if not source.user_confirmed or not any(f.section == "action" for f in source.facts):
            return Outcome("clarify", ("experience_facts_confirmation_required",)), ()
        tags = {t for f in source.facts for t in f.tags}
        if not set(request.required_tags) <= tags:
            return Outcome("clarify", ("required_experience_facts_missing",)), ()
        selected.append(source)
    return None, tuple(selected)


def provider_payload(request, sources):
    data = {k: getattr(request, k) for k in ["request_id", "session_id", "config_revision", "context_revision",
            "mode", "instruction", "difficulty", "selected_experience_ids", "required_tags"]}
    data["contract_version"] = VERSION
    data["sources"] = []
    for source in sources:
        item = {"source_id": source.source_id, "revision": source.revision, "kind": source.kind, "locator": source.locator}
        if source.kind == "experience":
            # Unapproved free-form notes never enter the provider input.
            item["facts"] = [{"fact_id": f.fact_id, "section": f.section,
                              "text": source.text[f.start:f.end], "tags": f.tags} for f in source.facts]
        else:
            item["text"] = source.text
            if source.kind == "transcript":
                item["final"] = True
        data["sources"].append(item)
    payload = json.dumps(data, ensure_ascii=False)
    if len(payload.encode("utf-8")) > 32768:
        raise ValueError("payload_size")
    return payload


def strict_json(raw):
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 16384:
        raise ValueError("response_size")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate_key")
            result[key] = value
        return result

    def invalid_constant(_):
        raise ValueError("non_finite_number")

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid_constant)


def validate_output(request, sources, raw, *, allow_selected_subset=False):
    """No expected answers/rubric: compare only against this request's trusted snapshot."""
    try:
        value = strict_json(raw)
    except (ValueError, TypeError, RecursionError, UnicodeError):
        return Outcome("rejected", ("invalid_json",), True)
    keys = {"contract_version", "request_id", "session_id", "config_revision", "context_revision", "mode",
            "decision", "difficulty", "text", "transcript_evidence", "reference_evidence", "star", "limitations"}
    if not isinstance(value, dict) or set(value) != keys:
        return Outcome("rejected", ("response_schema",), True)
    if (type(value["contract_version"]) is not int or value["contract_version"] != VERSION
            or any(value[k] != getattr(request, k) or type(value[k]) is not type(getattr(request, k))
                   for k in ["request_id", "session_id", "config_revision", "context_revision", "mode"])):
        return Outcome("rejected", ("response_identity",), True)
    if (not text(value["text"], 600, empty=True) or not isinstance(value["decision"], str)
            or not isinstance(value["difficulty"], str)
            or any(type(value[k]) is not list or len(value[k]) > 4 for k in
                   ["transcript_evidence", "reference_evidence", "star", "limitations"])
            or not all(isinstance(x, str) and x in LIMITATIONS for x in value["limitations"])
            or len(set(value["limitations"])) != len(value["limitations"])):
        return Outcome("rejected", ("response_schema",), True)
    catalog = {s.source_id: s for s in sources}
    evidence_views = {}
    used = set()
    for field, kind in [("transcript_evidence", "transcript"), ("reference_evidence", "reference")]:
        evidence_views[field] = []
        for item in value[field]:
            if not (isinstance(item, dict) and set(item) == {"source_id", "revision", "locator", "quote"}
                    and identifier(item["source_id"]) and integer(item["revision"])
                    and text(item["locator"], 200) and text(item["quote"], 400)):
                return Outcome("rejected", ("evidence_schema",), True)
            source = catalog.get(item["source_id"])
            if source is None or source.kind != kind or (kind == "transcript" and not eligible_transcript(source)):
                return Outcome("rejected", ("evidence_source",), True)
            if item["revision"] != source.revision or item["locator"] != source.locator or item["quote"] not in source.text:
                return Outcome("rejected", ("evidence_revision_or_quote",), True)
            key = (field, source.source_id, item["quote"])
            if key in used:
                return Outcome("rejected", ("duplicate_evidence",), True)
            used.add(key)
            evidence_views[field].append(dict(item))
    decision = value["decision"]
    if decision in {"hold", "clarify"}:
        needed = "insufficient_grounding" if request.mode == "presentation" else "missing_experience_facts"
        if (decision != ("hold" if request.mode == "presentation" else "clarify") or value["text"]
                or value["difficulty"] != "none" or value["star"] or used or value["limitations"] != [needed]):
            return Outcome("rejected", ("abstention_contract",), True)
        return Outcome(decision, (needed,), True)
    if request.mode == "presentation":
        if (decision != "question" or value["difficulty"] != request.difficulty
                or not value["text"].strip() or not value["transcript_evidence"] or value["star"]):
            return Outcome("rejected", ("presentation_contract",), True)
        expected_limits = [] if value["reference_evidence"] else ["related_reference_missing"]
        if value["limitations"] != expected_limits:
            return Outcome("rejected", ("reference_availability_marker",), True)
        card = {**identity(request), "mode": "presentation", "text": value["text"], "difficulty": request.difficulty,
                **evidence_views, "limitations": expected_limits, "review_required": True,
                "review_reason": "Question meaning and difficulty are not proven by structural checks."}
        return Outcome("draft", (), True, card)
    if (decision != "direction" or value["difficulty"] != "none" or value["text"] or used
            or not value["star"] or value["limitations"]):
        return Outcome("rejected", ("interview_contract",), True)
    groups = []
    group_ids = set()
    for group in value["star"]:
        if not (isinstance(group, dict) and set(group) == {"experience_id", "revision", "items"}
                and identifier(group["experience_id"]) and integer(group["revision"])
                and type(group["items"]) is list and 0 < len(group["items"]) <= 8):
            return Outcome("rejected", ("star_schema",), True)
        source = catalog.get(group["experience_id"])
        if (source is None or source.kind != "experience" or source.source_id in group_ids
                or group["revision"] != source.revision):
            return Outcome("rejected", ("star_experience",), True)
        group_ids.add(source.source_id)
        facts = {f.fact_id: f for f in source.facts}
        seen_facts = set()
        sections = set()
        shown_tags = set()
        items = []
        for item in group["items"]:
            if not (isinstance(item, dict) and set(item) == {"section", "fact_id"}
                    and isinstance(item["section"], str) and item["section"] in SECTIONS and identifier(item["fact_id"])):
                return Outcome("rejected", ("star_fact_schema",), True)
            fact = facts.get(item["fact_id"])
            if fact is None or fact.section != item["section"] or fact.fact_id in seen_facts:
                return Outcome("rejected", ("star_fact",), True)
            seen_facts.add(fact.fact_id)
            sections.add(fact.section)
            shown_tags.update(fact.tags)
            items.append({"section": fact.section, "text": source.text[fact.start:fact.end],
                          "source_id": source.source_id, "revision": source.revision, "fact_id": fact.fact_id,
                          "locator": source.locator, "start": fact.start, "end": fact.end,
                          "offset_unit": "unicode_codepoint"})
        if "action" not in sections:
            return Outcome("rejected", ("star_action_required",), True)
        if not set(request.required_tags) <= shown_tags:
            return Outcome("rejected", ("star_required_facts_missing",), True)
        registered_sections={fact.section for fact in source.facts} if allow_selected_subset is True else sections
        groups.append({"experience_id": source.source_id, "items": items,
                       "missing_sections": sorted(SECTIONS - registered_sections)})
    selected=set(request.selected_experience_ids)
    if group_ids != selected and not (allow_selected_subset is True and group_ids and group_ids<=selected):
        return Outcome("rejected", ("selected_experience_mismatch",), True)
    return Outcome("draft", (), True, {**identity(request), "mode": "interview", "experiences": groups,
                   "review_required": True, "review_reason": "Registered excerpts only; relevance still requires user review."})


def identity(request):
    return {"contract_version": VERSION, **{k: getattr(request, k) for k in ["request_id", "session_id",
            "config_revision", "context_revision"]}}


def state_reason(request, state):
    if not (isinstance(state, State) and identifier(state.session_id) and integer(state.config_revision)
            and integer(state.context_revision) and type(state.cancelled) is bool):
        return "invalid_state"
    if state.cancelled:
        return "cancelled"
    if (state.session_id, state.config_revision, state.context_revision) != (
            request.session_id, request.config_revision, request.context_revision):
        return "stale_context"
    return None


def run(request: Request, provider: Callable[[str], str], current_state: Callable[[], State]):
    """One synchronous bounded PoC call; an app must execute providers in a worker."""
    if not valid_request(request):
        return Outcome("rejected", ("invalid_request",))
    def observe():
        try:
            return state_reason(request, current_state())
        except Exception:
            return "state_unavailable"

    reason = observe()
    if reason:
        return Outcome("discarded", (reason,))
    early, sources = prepare(request)
    if early:
        return early
    try:
        payload = provider_payload(request, sources)
    except (ValueError, UnicodeError):
        return Outcome("rejected", ("input_size",))
    try:
        raw = provider(payload)
    except Exception:
        # Provider text/exception may contain private data: never echo it into a result/log.
        return Outcome("error", ("provider_failed",), True)
    reason = observe()
    if reason:
        return Outcome("discarded", (reason,), True)
    outcome = validate_output(request, sources, raw)
    reason = observe()
    return Outcome("discarded", (reason,), True) if reason else outcome


def request_from_dict(data):
    """Fixture loader, not an authenticated API ingress or consent implementation."""
    sources = []
    for raw in data["sources"]:
        source = dict(raw)
        source["facts"] = tuple(Fact(**{**f, "tags": tuple(f.get("tags", []))}) for f in source.get("facts", []))
        sources.append(Source(**source))
    return Request(**{**data, "sources": tuple(sources),
                      "selected_experience_ids": tuple(data.get("selected_experience_ids", [])),
                      "required_tags": tuple(data.get("required_tags", []))})
