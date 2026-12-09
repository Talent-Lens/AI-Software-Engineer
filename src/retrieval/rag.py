import json
import requests
from src.schema import Chunk, RetrievalResult
from src.indexing.chunker import format_chunk_with_context
from src.retrieval.graph_rag import GraphRetriever
from src.retrieval.retriever import HybridRetriever


def retrieve_context(
    collection,
    query,
    n_results=3,
    hybrid=True,
    rerank=False,
    use_graph=False,
    max_hops=1,
):
    if hybrid:
        hybrid_retriever = HybridRetriever(collection=collection)
        if use_graph:
            graph_retriever = GraphRetriever(hybrid_retriever=hybrid_retriever)
            return graph_retriever.retrieve(
                query=query,
                top_k=n_results,
                enable_graph_expansion=True,
                max_hops=max_hops,
                rerank=rerank,
            )
        return hybrid_retriever.retrieve(query=query, top_k=n_results, rerank=rerank)

    results = collection.query(query_texts=[query], n_results=n_results)

    retrieval_results = []
    if not results or not results.get("documents") or not results["documents"][0]:
        return retrieval_results

    for doc, meta, dist in zip(
        results["documents"][0], results["metadatas"][0], results["distances"][0]
    ):
        raw_imports = meta.get("imports", "[]")
        try:
            parsed_imports = json.loads(raw_imports) if raw_imports else []
        except Exception:
            parsed_imports = []

        chunk = Chunk(
            id=f"{meta['file_path']}::{meta['name']}::{meta['start_line']}",
            file_path=meta["file_path"],
            start_line=meta["start_line"],
            end_line=meta["end_line"],
            type=meta["type"],
            name=meta["name"],
            code=doc,
            parent_name=meta.get("parent_name") or None,
            imports=parsed_imports,
        )
        retrieval_results.append(RetrievalResult(chunk=chunk, score=dist, query=query))

    return retrieval_results


def build_prompt(question, retrieval_results):
    context = "\n\n---\n\n".join(
        format_chunk_with_context(r.chunk) for r in retrieval_results
    )
    return f"""You are a code assistant. Use the following code context to answer the question.

Context:
{context}

Question: {question}

Answer:"""


def ask_ollama(prompt, model="llama3.2:1b", timeout=60):
    from src.llm.fallbacks import deterministic_rag_fallback
    from src.llm.gateway import LLMUnavailableError, get_llm_gateway

    gateway = get_llm_gateway()
    try:
        res = gateway.generate(prompt=prompt, preferred_model=model, timeout=float(timeout))
        return res.text
    except LLMUnavailableError as err:
        gateway.record_fallback("rag", str(err), err.category)
        return deterministic_rag_fallback(prompt, reason=str(err))
    except Exception as e:
        gateway.record_fallback("rag", str(e), "unknown")
        return deterministic_rag_fallback(prompt, reason=str(e))


def rag_query(collection, question):
    retrieval_results = retrieve_context(collection, question)
    prompt = build_prompt(question, retrieval_results)
    return ask_ollama(prompt)
