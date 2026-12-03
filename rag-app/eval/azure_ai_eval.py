"""
VOLITELNÉ: hodnocení oficiálními evaluátory Azure AI Evaluation SDK (Groundedness, Relevance,
Retrieval, ResponseCompleteness) nad výsledky z run_eval.

Proč: náš run_eval má vlastní jednoduché LLM-as-judge prompty. SDK má evaluátory s promyšlenými
rubrikami (škála 1–5, práh 3) – dobré pro srovnání a pro předání výsledků dál (Foundry portál).

Instalace (není v image, balík je velký):
    pip install azure-ai-evaluation azure-identity
Postup:
    python -m eval.run_eval --jsonl --label baseline          # vytvoří eval/results/eval_<čas>.jsonl
    python -m eval.azure_ai_eval eval/results/eval_<čas>.jsonl

Přihlášení: Entra ID (DefaultAzureCredential) – API klíče jsou v našem prostředí vypnuté.
Model-soudce = chat deployment z AZURE_OPENAI_CHAT_DEPLOYMENT (nebo --deployment).
Poznámka: rozhraní SDK se vyvíjí; skript je napsaný podle dokumentace a na prostředí LP ho
je potřeba ověřit (verze balíku, api-version).

📖 RAG evaluátory: https://learn.microsoft.com/azure/foundry/concepts/evaluation-evaluators/rag-evaluators
📖 Lokální evaluace se SDK: https://learn.microsoft.com/azure/foundry-classic/how-to/develop/evaluate-sdk
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from scripts._common import setup


def _make(cls, model_config, credential):
    """Evaluátor s Entra ID; starší verze SDK parametr credential neznají."""
    try:
        return cls(model_config=model_config, credential=credential)
    except TypeError:
        return cls(model_config=model_config)


def main() -> None:
    p = setup(__doc__)
    p.add_argument("data", type=Path, help="JSONL z `run_eval --jsonl` (query, response, context, ground_truth)")
    p.add_argument("--deployment", default=os.getenv("AZURE_OPENAI_CHAT_DEPLOYMENT", "gpt-5.1"))
    p.add_argument("--api-version", default=os.getenv("AZURE_OPENAI_API_VERSION", "2024-10-21"))
    p.add_argument("--out", type=Path, default=None, help="kam uložit výsledky (JSON)")
    a = p.parse_args()

    try:
        from azure.ai.evaluation import (AzureOpenAIModelConfiguration, GroundednessEvaluator, RelevanceEvaluator,
                                         ResponseCompletenessEvaluator, RetrievalEvaluator, evaluate)
        from azure.identity import DefaultAzureCredential
    except ImportError:
        p.error("chybí balík: pip install azure-ai-evaluation azure-identity")

    model_config = AzureOpenAIModelConfiguration(azure_endpoint=os.environ["AZURE_OPENAI_ENDPOINT"],
                                                 azure_deployment=a.deployment, api_version=a.api_version)
    credential = DefaultAzureCredential()
    evaluators = {
        "groundedness": _make(GroundednessEvaluator, model_config, credential),    # odpověď ↔ úryvky (přesnost)
        "relevance": _make(RelevanceEvaluator, model_config, credential),          # odpověď ↔ otázka
        "retrieval": _make(RetrievalEvaluator, model_config, credential),          # úryvky ↔ otázka
        "completeness": _make(ResponseCompletenessEvaluator, model_config, credential),  # odpověď ↔ očekávaná
    }
    result = evaluate(
        data=str(a.data),
        evaluators=evaluators,
        evaluator_config={"default": {"column_mapping": {
            "query": "${data.query}", "response": "${data.response}",
            "context": "${data.context}", "ground_truth": "${data.ground_truth}"}}},
    )
    print(json.dumps(result.get("metrics", {}), ensure_ascii=False, indent=2))
    out = a.out or a.data.with_suffix(".azure_ai_eval.json")
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"Výsledky: {out}")


if __name__ == "__main__":
    main()
