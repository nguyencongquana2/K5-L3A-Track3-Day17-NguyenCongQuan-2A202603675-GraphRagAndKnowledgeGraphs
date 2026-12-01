"""Part 6 — GraphRAG: answer by walking the knowledge graph, not by ranking chunks.

    seeds     entities/symbols named in the question  +  pages BM25 likes best
    expand    breadth-first walk up to `hops`, skipping structural edges and hub nodes
    textualize  typed facts  "head -[REL]-> tail  (source; evidence)"  + best chunk per reached page

Global/community summaries (Edge et al., 2024) are a stretch goal; this is the *local* variant.

    python -m kb.graph_rag "Can I use the 3D view together with map mode?"
    python -m kb.graph_rag --related "map mode"
"""
from __future__ import annotations

import argparse
import re
from collections import deque
from functools import lru_cache

from . import llm
from .flat_rag import generate
from .graph_build import canon, load
from .retriever import get_retriever, tokenize

SKIP_RELATIONS = {"IN_SECTION", "NEXT", "MEMBER_OF"}   # structural: they connect everything to everything
HUB_DEGREE = 40                                        # do not expand *through* nodes busier than this
MAX_FACTS = 40
MAX_PAGES = 6


@lru_cache(maxsize=1)
def graph():
    return load()


def _label(g, n: str) -> str:
    return g.nodes[n].get("label", n)


# --------------------------------------------------------------------------- seeds
def seeds(question: str, g=None, k_pages: int = 3) -> list[str]:
    """Return seed node ids for the question, most specific first, no duplicates:
      1. every Symbol / Entity node whose canonical label occurs in the question
         (match whole words; for single-word labels require length >= 4 to avoid noise),
      2. the pages of the top-`k_pages` BM25 chunks for the question ("page:<slug>").
    """
    g = g if g is not None else graph()
    text = " " + re.sub(r"\s+", " ", question.lower()) + " "
    out: list[str] = []
    for label, nodes in _label_index(g):
        pattern = r"(?<![a-z0-9_.])" + re.escape(label) + r"(?![a-z0-9_])"
        m = re.search(pattern, text)
        if not m:
            continue
        out.extend(n for n in nodes if n not in out)
        # mask the match so "map" cannot fire again inside an already matched "map mode"
        text = text[:m.start()] + " " * (m.end() - m.start()) + text[m.end():]
        if len(out) >= MAX_LABEL_SEEDS:
            break
    for c in get_retriever().search(question, k_pages):
        pid = f"page:{c['slug']}"
        if pid in g and pid not in out:
            out.append(pid)
    return out


MAX_LABEL_SEEDS = 8


def _label_index(g) -> list[tuple[str, list[str]]]:
    """(canonical label, node ids) of every Symbol/Entity node, longest label first."""
    cached = getattr(g, "_kb_label_index", None)
    if cached is not None and cached[0] == g.number_of_nodes():
        return cached[1]
    by_label: dict[str, list[str]] = {}
    for n, d in g.nodes(data=True):
        if not str(n).startswith(("sym:", "ent:")):
            continue
        label = canon(d.get("label", ""))
        if not label or (" " not in label and "." not in label and len(label) < 4):
            continue
        by_label.setdefault(label, []).append(n)
    index = sorted(by_label.items(), key=lambda kv: (-len(kv[0]), kv[0]))
    g._kb_label_index = (g.number_of_nodes(), index)
    return index


# --------------------------------------------------------------------------- expand
def expand(g, start: list[str], hops: int = 2) -> tuple[set[str], list[tuple]]:
    """Breadth-first walk from the seeds over edges in BOTH directions (g.out_edges and
    g.in_edges), up to `hops` steps. Ignore edges whose relation is in SKIP_RELATIONS.
    A node with total degree > HUB_DEGREE may be reached but is not expanded further
    (seeds are always expanded). Returns (visited nodes, list of traversed edges as
    (u, v, data) tuples, each edge once)."""
    seeds_set = [n for n in dict.fromkeys(start) if n in g]
    visited: set[str] = set(seeds_set)
    seen_edges: set[tuple] = set()
    edges: list[tuple] = []
    queue = deque((n, 0) for n in seeds_set)
    is_seed = set(seeds_set)
    while queue:
        node, depth = queue.popleft()
        if depth >= hops:
            continue
        if node not in is_seed and g.degree(node) > HUB_DEGREE:
            continue                                   # reached, but do not walk through a hub
        for u, v, k, d in list(g.out_edges(node, keys=True, data=True)) + list(g.in_edges(node, keys=True, data=True)):
            if d.get("relation") in SKIP_RELATIONS:
                continue
            if (u, v, k) not in seen_edges:
                seen_edges.add((u, v, k))
                edges.append((u, v, d))
            other = v if u == node else u
            if other not in visited:
                visited.add(other)
                queue.append((other, depth + 1))
    return visited, edges


# --------------------------------------------------------------------------- textualize
def _edge_score(d: dict, question_tokens: set[str], g, u, v) -> float:
    """Prefer semantic (llm) edges and edges whose endpoints share words with the question."""
    words = set(tokenize(_label(g, u) + " " + _label(g, v)))
    return {"llm": 3.0, "derived": 1.0}.get(d.get("layer"), 0.5) + len(words & question_tokens)


def textualize(g, question: str, nodes: set[str], edges: list[tuple]) -> tuple[str, list[str]]:
    """Turn the subgraph into LLM context. Returns (context text, page slugs used).

    * Facts: keep llm-layer and RELATED/LINKS_TO/MENTIONS edges, rank them with _edge_score,
      keep the top MAX_FACTS, one line each:
          Chart.layout -[REQUIRES]-> chart.load   [graph-nexus-api-chart-layout] "evidence..."
      (llm edges carry an evidence quote; other edges just the source slug).
    * Passages: for the reached pages (page:<slug> nodes), rank them by how many kept facts
      cite them, keep MAX_PAGES, and add the best BM25 chunk *from that page* for the question.
      Format passages as "[slug] text" so generate() can cite them.
    """
    qtok = set(tokenize(question))
    scored = []
    for u, v, d in edges:
        rel = d.get("relation")
        if d.get("layer") != "llm" and rel not in FACT_RELATIONS:
            continue
        if rel == "RELATED":
            cites = [n[5:] for n in (u, v) if str(n).startswith("page:")]
            line = f"{_label(g, u)} -[RELATED (shares {d.get('weight', '?')} concepts)]-> {_label(g, v)}   " \
                   f"[{', '.join(cites)}]"
        else:
            cites = [d.get("source")] if d.get("source") else []
            line = f"{_label(g, u)} -[{rel}]-> {_label(g, v)}   [{d.get('source', '')}]"
            if d.get("evidence"):
                line += f' "{d["evidence"]}"'
        scored.append((_edge_score(d, qtok, g, u, v), line, cites))
    scored.sort(key=lambda x: -x[0])
    facts, cites_count, seen = [], {}, set()
    for _, line, cites in scored:
        if line in seen:
            continue
        seen.add(line)
        facts.append(line)
        for s in cites:
            cites_count[s] = cites_count.get(s, 0) + 1
        if len(facts) >= MAX_FACTS:
            break

    reached = [n[5:] for n in nodes if str(n).startswith("page:")]
    best = _best_chunks(question, reached)
    # Rank pages by fact citations AND by how well their best chunk matches the question (both
    # normalised to [0, 1]). Citations alone favour hub pages that are cited by many MENTIONS facts
    # (q11 lost the about-security seed that way); the sum raised graph gold-page recall 86% -> 96%.
    max_c = max(cites_count.values(), default=0) or 1
    max_b = max((b for b, _ in best.values()), default=0.0) or 1.0
    rank = lambda s: cites_count.get(s, 0) / max_c + best.get(s, (0.0, None))[0] / max_b
    ranked = sorted(reached, key=lambda s: (-rank(s), s))
    pages = [s for s in ranked if best.get(s, (0, None))[1] is not None][:MAX_PAGES]
    passages = [f"[{s}] {best[s][1]['text']}" for s in pages]
    context = "Knowledge graph facts (head -[RELATION]-> tail   [source page] \"evidence\"):\n" \
              + ("\n".join(facts) or "(none)") \
              + "\n\nPassages from the most relevant pages:\n\n" + "\n\n".join(passages)
    return context, pages


FACT_RELATIONS = {"RELATED", "LINKS_TO", "MENTIONS"}


def _best_chunks(question: str, slugs: list[str]) -> dict[str, tuple[float, dict | None]]:
    """For each page slug: (best BM25 score, its best chunk for the question)."""
    r = get_retriever()
    by_slug = _chunks_by_slug()
    scores = r.bm25.scores(tokenize(question))
    out = {}
    for s in slugs:
        idx = by_slug.get(s, [])
        if not idx:
            out[s] = (0.0, None)
            continue
        i = max(idx, key=lambda j: scores[j])
        out[s] = (scores[i], r.chunks[i])
    return out


@lru_cache(maxsize=1)
def _chunks_by_slug() -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for i, c in enumerate(get_retriever().chunks):
        out.setdefault(c["slug"], []).append(i)
    return out


# --------------------------------------------------------------------------- answer
def answer(question: str, hops: int = 2, hybrid: bool = False) -> dict:
    """GraphRAG answer. hybrid=True also appends the flat-RAG top-4 chunks (graph + text)."""
    g = graph()
    start = seeds(question, g)
    nodes, edges = expand(g, start, hops)
    context, pages = textualize(g, question, nodes, edges)
    if hybrid:
        extra = [c for c in get_retriever().search(question, 4) if c["slug"] not in pages]
        context += "\n\n" + "\n\n".join(f"[{c['slug']}] {c['text']}" for c in extra)
        pages += list(dict.fromkeys(c["slug"] for c in extra))
    return {"answer": generate(question, context), "pages": pages, "seeds": start[:10],
            "subgraph": {"nodes": len(nodes), "edges": len(edges)},
            "context_tokens": llm.approx_tokens(context)}


def related(entity: str, g=None) -> list[str]:
    """Every semantic (llm-layer) edge touching an entity, for exploration in class."""
    g = g or graph()
    key = canon(entity)
    nodes = [n for n, d in g.nodes(data=True) if canon(d.get("label", "")) == key]
    out = []
    for n in nodes:
        for u, v, d in list(g.out_edges(n, data=True)) + list(g.in_edges(n, data=True)):
            if d.get("layer") == "llm":
                out.append(f"{_label(g, u)} -[{d['relation']}]-> {_label(g, v)}  [{d['source']}]")
    return sorted(set(out))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("question", nargs="*")
    ap.add_argument("--related")
    ap.add_argument("--hybrid", action="store_true")
    args = ap.parse_args()
    if args.related:
        print("\n".join(related(args.related)) or "(no semantic edges: did you build with the LLM layer?)")
    else:
        q = " ".join(args.question) or "Can I use the 3D view together with map mode?"
        out = answer(q, hybrid=args.hybrid)
        print(out["answer"], "\n\npages:", ", ".join(out["pages"]))
        print("seeds:", out["seeds"], "| subgraph:", out["subgraph"])
