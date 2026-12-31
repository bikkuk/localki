from __future__ import annotations

TAG_IMPORTANCE: dict[str, float] = {
    'Bilanz': 1.4,
    'Jahresabschluss': 1.4,
    'Steuerbescheid': 1.4,
    'Betriebsprüfung': 1.3,
    'Umsatzsteuer': 1.3,
    'Vertrag': 1.2,
    'Gutachten': 1.2,
    'Vollmacht': 1.2,
    'Urteil': 1.2,
    'Beschluss': 1.2,
    'Arbeitsvertrag': 1.1,
    'Lohnabrechnung': 1.1,
    'Personalakte': 1.1,
    'Zeugnis': 1.1,
    'Krankmeldung': 1.1,
}


def rerank(hits: list[dict], top_k: int) -> list[dict]:
    for hit in hits:
        base = hit['score']
        importance = TAG_IMPORTANCE.get(hit.get('doc_category', ''), 1.0)
        hit['reranked_score'] = round(base * 0.68 + importance * 0.32, 4)
    hits.sort(key=lambda h: h['reranked_score'], reverse=True)
    return hits[:top_k]
