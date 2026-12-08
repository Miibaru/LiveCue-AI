"""Bounded lexical candidates from explicitly selected current memory material.

No embeddings, FTS, file IO or model calls. A score is lexical overlap only;
candidates still require current-source and semantic review before delivery.
"""

from dataclasses import dataclass
import re
import unicodedata

from ..domain.materials import MaterialCitation,MaterialLibrary,MaterialDenied


@dataclass(frozen=True)
class SearchCandidate:
    citation: MaterialCitation
    lexical_score: float
    matched_terms: int
    review_required: bool = True


def _normalized(text):return unicodedata.normalize('NFC',text).casefold()


def _terms(text):
    terms=set()
    for word in re.findall(r'[^\W_]+',_normalized(text),flags=re.UNICODE):
        if len(word)<2:continue
        terms.add(('word',word))
        # Korean spacing/particles: overlapping syllable pairs, no stemming claim.
        for run in re.findall(r'[가-힣]{2,}',word):
            terms.update(('pair',run[i:i+2]) for i in range(len(run)-1))
    return terms


class MaterialSearch:
    MAX_QUERY_CHARACTERS=256
    MAX_RESULTS=5
    CHUNK_CHARACTERS=400
    CHUNK_STEP=300
    MAX_CHUNKS=16384

    def __init__(self,library):
        if type(library) is not MaterialLibrary:raise ValueError('Trusted material library required')
        self._library=library

    def search(self,query,selection,*,top_k=3):
        if (type(query) is not str or not 1<=len(query)<=self.MAX_QUERY_CHARACTERS
                or any(0xD800<=ord(c)<=0xDFFF or ord(c)<32 and c not in '\r\n\t' for c in query)):
            raise MaterialDenied('invalid_material_query')
        terms=_terms(query)
        if not terms:raise MaterialDenied('material_query_terms_required')
        if type(top_k) is not int or not 1<=top_k<=self.MAX_RESULTS:raise MaterialDenied('invalid_search_limit')
        sources=self._library.select(selection);ranked=[];chunks=0
        total_weight=sum(2 if kind=='word' else 1 for kind,_ in terms)
        for source in sources:
            # Half-open original spans; normalization affects scoring only.
            for start in range(0,len(source.text),self.CHUNK_STEP):
                chunks+=1
                if chunks>self.MAX_CHUNKS:raise MaterialDenied('material_search_work_limit')
                end=min(start+self.CHUNK_CHARACTERS,len(source.text));chunk=source.text[start:end]
                if not chunk.strip():continue
                normalized=_normalized(chunk);words=set(re.findall(r'[^\W_]+',normalized,flags=re.UNICODE))
                matched=[(kind,value) for kind,value in terms if kind=='word' and value in words]
                matched.extend((kind,value) for kind,value in terms if kind=='pair' and value in normalized)
                if not matched:continue
                score=sum(2 if kind=='word' else 1 for kind,_ in matched)/total_weight
                ranked.append((score,len(matched),source.document_id,start,end,source.revision))
        ranked.sort(key=lambda x:(-x[0],-x[1],x[2],x[3]))
        # Prefer distinct passages. Heavily overlapping windows of one source do
        # not consume all top-k slots; repeated text at other locations is valid.
        selected=[]
        for row in ranked:
            _,_,doc,start,end,_=row
            if any(doc==old[2] and max(0,min(end,old[4])-max(start,old[3]))>=min(end-start,old[4]-old[3])/2 for old in selected):continue
            selected.append(row)
            if len(selected)==top_k:break
        result=tuple(SearchCandidate(self._library.cite(doc,rev,start,end),score,count)
                     for score,count,doc,start,end,rev in selected)
        # Detect any selected document edit, even when that document got no hit.
        self._library.select(selection)
        return result

    def validate(self,candidate):
        if (type(candidate) is not SearchCandidate or candidate.review_required is not True
                or type(candidate.lexical_score) is not float or not 0<candidate.lexical_score<=1
                or type(candidate.matched_terms) is not int or candidate.matched_terms<1):
            raise MaterialDenied('invalid_search_candidate')
        return self._library.validate_citation(candidate.citation)
