"""
AIFOD Daily AI News Aggregator - LLM Filtering & Synthesis Module.

Purpose:
    Leverages Google Gemini Generative AI to evaluate candidate news stories against
    AIFOD's mission criteria, ensure geographical balance between South Korea and Japan,
    and generate rich English summaries, strategic insights, and practitioner Q&As.

Two-Stage AI Architecture:
    Initial Headline Pool:
        - Ingests up to 70 deduplicated articles (up to 35 date-sorted headlines each from KR and JP pools).
    Stage 1: Country-Balanced Candidate Selection
        - Uses Gemini structured JSON mode to pick the top 10 KR and top 10 JP candidate stories
          (20 total, configurable via STAGE1_CANDIDATES_PER_COUNTRY) based on relevance to AI divide,
          ODA, capacity building, and policy.
    Enrichment Intermission:
        - Resolves canonical publisher URLs and scrapes full lead paragraphs / OpenGraph text for candidates.
    Stage 2: Deep Factual Synthesis
        - Prompts Gemini with rich source text to generate the final curated digest
          (default: FINAL_ARTICLE_COUNT=3 — 1 top story from KR, 1 top story from JP,
          and 1 most important story of the day regardless of origin, resulting in
          strictly 2 KR + 1 JP or 1 KR + 2 JP when both countries are available).
        - Marks the single highest-impact story overall with `is_top_story: true` and
          places it first, with retry-with-feedback validation for count and balance.
        - Generates dense factual summaries (actors, dates, venues), strategic "So What?" insights,
          and a practitioner policy dilemma with recommended stance.
    Post-Generation Guardrail:
        - Runs pairwise RapidFuzz similarity checks (< 55%) across final English titles to ensure
          no duplicate coverage slips through the synthesis phase.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import google.generativeai as genai
from rapidfuzz import fuzz

from src.config import (
    FINAL_ARTICLE_COUNT,
    GEMINI_API_KEY,
    GEMINI_STAGE1_MODEL,
    GEMINI_STAGE2_MODEL,
    STAGE1_CANDIDATES_PER_COUNTRY,
)
from src.rss_parser import enrich_candidate_articles


# ===========================================================================
# NewsFilter Class Definition
# ===========================================================================

class NewsFilter:
    """
    Orchestrates the two-stage LLM evaluation, enrichment, and synthesis pipeline.
    """

    def __init__(
        self,
        api_key: str | None = None,
        model_name: str | None = None,
        stage1_model_name: str | None = None,
    ) -> None:
        """
        Initializes the Gemini model clients.

        Args:
            api_key: Optional Gemini API key. Defaults to GEMINI_API_KEY from src.config.
            model_name: Optional Gemini model name for synthesis (Stage 2). Defaults to GEMINI_STAGE2_MODEL.
            stage1_model_name: Optional Gemini model name for candidate selection (Stage 1).
                               Defaults to GEMINI_STAGE1_MODEL (gemini-3.5-flash-lite).
        """
        self.api_key: str | None = api_key or GEMINI_API_KEY
        self.model_name: str = model_name or GEMINI_STAGE2_MODEL
        self.stage1_model_name: str = stage1_model_name or GEMINI_STAGE1_MODEL
        if not self.api_key:
            raise ValueError(
                "Gemini API key is required. Set GEMINI_API_KEY or GOOGLE_API_KEY in .env "
                "or provide it to NewsFilter(api_key=...)."
            )

        genai.configure(api_key=self.api_key)
        # Using gemini-3.5-flash-lite for cost-effective, high-throughput stage 1 candidate filtering
        self.stage1_model = genai.GenerativeModel(
            self.stage1_model_name,
            generation_config={"response_mime_type": "application/json"}
        )
        # Using gemini-3.8-flash for deep synthesis, nuanced reasoning, and structured JSON output
        self.model = genai.GenerativeModel(
            self.model_name,
            generation_config={"response_mime_type": "application/json"}
        )

    # =======================================================================
    # Stage 1: Country-Balanced Candidate Selection
    # =======================================================================

    def select_candidates(self, articles: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """
        Stage 1: Evaluates candidate headlines from an initial pool of up to 70 deduplicated
        stories (up to 35 KR, 35 JP) and selects the top candidates from South Korea and
        Japan (default: 10 KR and 10 JP, total 20 candidates).

        Args:
            articles: Deduplicated event stories from parse_and_filter_articles().

        Returns:
            List of selected candidate article dictionaries (up to 10 KR, 10 JP).
        """
        kr_pool = [a for a in articles if a.get("country") == "KR"][:35]
        jp_pool = [a for a in articles if a.get("country") == "JP"][:35]

        if not kr_pool and not jp_pool:
            return []

        kr_target = min(len(kr_pool), STAGE1_CANDIDATES_PER_COUNTRY)
        jp_target = min(len(jp_pool), STAGE1_CANDIDATES_PER_COUNTRY)

        # Compact line-based representation to drastically cut token consumption
        kr_lines = "\n".join(f"[{f'KR_{i}'}] {a.get('title', '').strip()} (Source: {a.get('source', '').strip()})" for i, a in enumerate(kr_pool))
        jp_lines = "\n".join(f"[{f'JP_{i}'}] {a.get('title', '').strip()} (Source: {a.get('source', '').strip()})" for i, a in enumerate(jp_pool))

        prompt = f"""You are an expert news analyst for the **AI for Developing Countries Forum (AIFOD)**.
Your task is to analyze candidate AI news headlines from the initial pool of South Korea and Japan articles below and select the **top {kr_target} most relevant, impactful, and distinct candidate stories from South Korea** and the **top {jp_target} from Japan** (total {kr_target + jp_target} candidates).

### AIFOD Mission & Core Topics:
1. **Bridging the AI Gap**: Actions, policies, or projects addressing the AI digital divide between developed and developing nations (the Global South).
2. **AI Governance & Social Equity**: Ethical guidelines, regulatory frameworks, human rights, and social equity in AI.
3. **Capacity Building & Education**: AI education, skills development, or human resource initiatives with potential international applicability.
4. **International Cooperation & ODA**: Official Development Assistance (e.g. KOICA, JICA), bilateral/multilateral agreements, or development aid involving AI.
5. **AI for Social Good**: AI applications in healthcare, education, agriculture, climate mitigation, disaster prevention, or public service.

### Critical Rules:
- **Zero Duplicate Events**: Do not select multiple articles that report on the same underlying announcement, event, or press release.
- **Thematic Diversity**: Select stories representing different dimensions of AI (e.g. diplomacy/ODA, regulation, climate/social good, education).

South Korea Articles ({len(kr_pool)} total):
{kr_lines}

Japan Articles ({len(jp_pool)} total):
{jp_lines}

### Response Format:
Respond with ONLY a valid JSON object in this format:
{{
  "selected_ids": ["KR_0", "KR_1", "...", "JP_0", "JP_1", "..."]
}}
"""
        max_retries: int = 3
        for attempt in range(max_retries):
            try:
                resp = self.stage1_model.generate_content(prompt)
                data = json.loads(resp.text.strip())
                cand_ids: list[str] = data.get("selected_ids", [])

                candidates: list[dict[str, Any]] = []
                seen_cids: set[str] = set()
                for cid in cand_ids:
                    if not isinstance(cid, str) or cid in seen_cids:
                        continue
                    seen_cids.add(cid)
                    try:
                        if cid.startswith("KR_"):
                            idx = int(cid.split("_")[1])
                            if 0 <= idx < len(kr_pool):
                                candidates.append(kr_pool[idx])
                        elif cid.startswith("JP_"):
                            idx = int(cid.split("_")[1])
                            if 0 <= idx < len(jp_pool):
                                candidates.append(jp_pool[idx])
                    except (ValueError, IndexError):
                        continue

                if candidates:
                    # Guarantee both countries remain represented in Stage 2 whenever available
                    has_kr_selected = any(c.get("country") == "KR" for c in candidates)
                    has_jp_selected = any(c.get("country") == "JP" for c in candidates)
                    if kr_pool and not has_kr_selected:
                        candidates.extend(kr_pool[:kr_target])
                    if jp_pool and not has_jp_selected:
                        candidates.extend(jp_pool[:jp_target])
                    return candidates
            except Exception as e:
                print(f"[LLM] Candidate selection attempt {attempt + 1} error: {e}")
                time.sleep(2)

        # Graceful fallback: take top targets from KR and JP pools if model call fails
        return kr_pool[:kr_target] + jp_pool[:jp_target]

    # =======================================================================
    # Stage 2: Deep Factual Synthesis & Strategic Analysis
    # =======================================================================

    @staticmethod
    def _parse_and_filter_synthesized_items(
        items: list[dict[str, Any]],
        enriched_candidates: list[dict[str, Any]],
        target_count: int,
        require_both_countries: bool,
    ) -> tuple[list[dict[str, Any]], bool]:
        """
        Validates, deduplicates, and balances Stage 2 synthesized article items.

        Returns:
            Tuple of (selected_articles, is_valid), where is_valid is True when
            selected_articles reaches target_count and satisfies bilateral country
            coverage (at least 1 KR and 1 JP when require_both_countries is True).
        """
        deduped: list[dict[str, Any]] = []
        seen_indices: set[int] = set()

        for item in items:
            if not isinstance(item, dict):
                continue
            c_idx = item.get("candidate_index")
            if (
                isinstance(c_idx, int)
                and not isinstance(c_idx, bool)
                and 0 <= c_idx < len(enriched_candidates)
                and c_idx not in seen_indices
            ):
                seen_indices.add(c_idx)
                orig = enriched_candidates[c_idx]
                title_candidate = (item.get("english_title") or orig.get("title", "")).strip()

                # Post-generation guardrail: verify no duplicate English titles slip through
                is_duplicate: bool = any(
                    fuzz.token_set_ratio(title_candidate.lower(), existing["english_title"].lower()) > 55
                    for existing in deduped
                )
                if is_duplicate:
                    continue

                deduped.append({
                    "original_title": orig.get("title", ""),
                    "english_title": title_candidate,
                    "english_summary": item.get("english_summary", ""),
                    "aifod_insight": item.get("aifod_insight", ""),
                    "aifod_question": item.get("aifod_question", ""),
                    "aifod_suggested_answer": item.get("aifod_suggested_answer", ""),
                    "link": orig.get("canonical_link") or orig.get("link", ""),
                    "source": orig.get("source", ""),
                    "country": orig.get("country", ""),
                    "published": orig.get("published", ""),
                    "is_top_story": bool(item.get("is_top_story", False)),
                })

        if not deduped:
            return [], False

        if not require_both_countries:
            selected = deduped[:target_count]
            is_valid = len(selected) == target_count
        else:
            top_slice = deduped[:target_count]
            kr_in_top = any(a.get("country") == "KR" for a in top_slice)
            jp_in_top = any(a.get("country") == "JP" for a in top_slice)

            if kr_in_top and jp_in_top:
                selected = top_slice
                is_valid = len(selected) == target_count
            else:
                missing_country = "KR" if not kr_in_top else "JP"
                replacement = next(
                    (a for a in deduped[target_count:] if a.get("country") == missing_country),
                    None,
                )
                if replacement is not None and target_count >= 1:
                    selected = top_slice[: target_count - 1] + [replacement]
                    is_valid = len(selected) == target_count
                else:
                    selected = top_slice
                    is_valid = False

        # Normalize is_top_story so exactly one article (placed first) is marked top story
        if selected:
            top_idx = next((idx for idx, r in enumerate(selected) if r.get("is_top_story")), 0)
            for idx, r in enumerate(selected):
                r["is_top_story"] = (idx == top_idx)
            if top_idx != 0:
                top_item = selected.pop(top_idx)
                selected.insert(0, top_item)

        return selected, is_valid

    def synthesize_articles(
        self,
        enriched_candidates: list[dict[str, Any]],
        target_count: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        Stage 2: Generates rich factual summaries, strategic insights, and practitioner Q&As
        for the final curated articles (default: FINAL_ARTICLE_COUNT=3 — 1 KR, 1 JP, and
        1 most important story of the day regardless of origin).

        Args:
            enriched_candidates: Candidates containing canonical URLs and full article snippets.
            target_count: Optional override for number of final articles. Defaults to FINAL_ARTICLE_COUNT.

        Returns:
            List of synthesized article dictionaries ready for the email template, ordered with
            the single most important story (`is_top_story=True`) first.
        """
        if not enriched_candidates:
            return []

        effective_target: int = min(
            max(1, target_count if target_count is not None else FINAL_ARTICLE_COUNT),
            len(enriched_candidates),
        )
        has_kr: bool = any(c.get("country") == "KR" for c in enriched_candidates)
        has_jp: bool = any(c.get("country") == "JP" for c in enriched_candidates)
        require_both: bool = has_kr and has_jp and effective_target >= 2

        if require_both and effective_target == 3:
            balance_rules = """### Selection & Country Balance Rules (MANDATORY):
You MUST select **exactly 3 completely distinct articles** following this exact composition:
1. **1 top article from South Korea (KR)**: The most impactful South Korean story for AIFOD's mission.
2. **1 top article from Japan (JP)**: The most impactful Japanese story for AIFOD's mission.
3. **1 wildcard article (Most Important of the Day)**: The single most important remaining story of the day regardless of origin (**either KR or JP**).

This means your 3 selected articles MUST be strictly **2 KR + 1 JP** OR **1 KR + 2 JP** (never 3 from the same country) and must cover **3 completely distinct events** (zero duplicate coverage).
Order the `"articles"` array in descending order of overall importance for AIFOD's mission (the single most important story of the day FIRST). Set `"is_top_story": true` ONLY on that #1 story and `false` on the remaining 2 stories."""
        elif require_both and effective_target > 3:
            balance_rules = f"""### Selection & Country Balance Rules (MANDATORY):
You MUST select **exactly {effective_target} completely distinct articles**: at least **1 article from South Korea (KR)**, at least **1 article from Japan (JP)**, and the remaining **{effective_target - 2} slots** filled by the highest-impact stories regardless of origin.
Order the `"articles"` array in descending order of overall importance for AIFOD's mission (the single most important story of the day FIRST). Set `"is_top_story": true` ONLY on that #1 story and `false` on the remaining stories."""
        elif require_both and effective_target == 2:
            balance_rules = """### Selection & Country Balance Rules (MANDATORY):
You MUST select **exactly 2 completely distinct articles**: **1 from South Korea (KR)** and **1 from Japan (JP)**.
Order the `"articles"` array in descending order of overall importance for AIFOD's mission (the single most important story of the day FIRST). Set `"is_top_story": true` ONLY on that #1 story and `false` on the second story."""
        else:
            balance_rules = f"""### Selection Rules (MANDATORY):
You MUST select **exactly {effective_target} completely distinct article(s)** chosen purely by highest impact for AIFOD's mission from the available candidates.
Order the `"articles"` array in descending order of overall importance (the single most important story of the day FIRST). Set `"is_top_story": true` ONLY on that #1 story and `false` on any remaining stories."""

        payload = []
        for i, c in enumerate(enriched_candidates):
            payload.append({
                "candidate_index": i,
                "country": c.get("country", ""),
                "original_title": c.get("title", ""),
                "source": c.get("source", ""),
                "article_text": c.get("full_snippet", "")
            })

        prompt = f"""You are an expert news analyst for the **AI for Developing Countries Forum (AIFOD)**.
From the {len(enriched_candidates)} enriched candidate articles below, select the **top {effective_target} most impactful articles** of the day for AIFOD's mission.

{balance_rules}

### Output Quality & Non-Overlap Rules:
1. **`english_title`**: Natural, accurate, professional English translation of the headline.
2. **`english_summary` (Dense & Factual)**: A high-quality 3-4 sentence factual summary in English highlighting WHAT happened. You MUST include concrete entities, dates, venues, partner nations, technical details, or policy specifics present in the source text. Do NOT use generic filler or merely repeat the title.
3. **`aifod_insight` (Strategic "So What?")**: A focused 2-3 sentence strategic analysis explaining the direct significance/implication specifically for AIFOD's mission and developing nations (Global South opportunities, equity, or policy impact). Must NOT rehash facts from the summary.
4. **`aifod_question` (Forward-Looking Dilemma)**: A critical, forward-looking strategic question that AIFOD practitioners should ask policymakers or international partners.
5. **`aifod_suggested_answer` (Actionable Stance)**: A concise, actionable 1-2 sentence recommendation or stance representing AIFOD's perspective on how to address the above question.
6. **`is_top_story`**: Boolean (`true` for the single #1 most important article overall, `false` for all other articles).

Candidate Articles:
{json.dumps(payload, ensure_ascii=False, indent=2)}

### Response Format:
Respond with ONLY a valid JSON object in this format:
{{
  "articles": [
    {{
      "candidate_index": 0,
      "is_top_story": true,
      "english_title": "...",
      "english_summary": "...",
      "aifod_insight": "...",
      "aifod_question": "...",
      "aifod_suggested_answer": "..."
    }}
  ]
}}
"""
        max_retries: int = 3
        best_partial_results: list[dict[str, Any]] = []
        best_score: tuple[int, int] = (-1, -1)
        retry_feedback: str = ""

        for attempt in range(max_retries):
            try:
                resp = self.model.generate_content(prompt + retry_feedback)
                data = json.loads(resp.text.strip())
                items: list[dict[str, Any]] = data.get("articles", [])

                results, is_valid = self._parse_and_filter_synthesized_items(
                    items=items,
                    enriched_candidates=enriched_candidates,
                    target_count=effective_target,
                    require_both_countries=require_both,
                )

                kr_selected = sum(1 for r in results if r.get("country") == "KR")
                jp_selected = sum(1 for r in results if r.get("country") == "JP")
                country_ok: bool = (kr_selected >= 1 and jp_selected >= 1) if require_both else True

                if results and is_valid:
                    return results

                current_score = (int(country_ok), len(results))
                if results and current_score > best_score:
                    best_partial_results = results
                    best_score = current_score

                violation_msg = (
                    f"Got {len(results)} distinct articles ({kr_selected} KR, {jp_selected} JP); "
                    f"must return exactly {effective_target} distinct non-duplicate articles"
                    + (" with at least 1 KR and at least 1 JP." if require_both else ".")
                )
                print(f"[LLM] Deep synthesis attempt {attempt + 1} constraint warning: {violation_msg}")
                retry_feedback = (
                    f"\n\nCRITICAL CORRECTION FOR PREVIOUS ATTEMPT: {violation_msg} "
                    "Do not repeat events or exceed similarity thresholds. Return valid JSON now."
                )
            except Exception as exc:
                print(f"[LLM] Deep synthesis attempt {attempt + 1} error: {exc}")
                retry_feedback = ""

            if attempt < max_retries - 1:
                time.sleep(2)

        if best_partial_results:
            print(
                f"[LLM] Warning: Returning best partial synthesis result ({len(best_partial_results)} articles) "
                "after exhausting retries."
            )
            return best_partial_results

        return []

    # =======================================================================
    # Pipeline Orchestration
    # =======================================================================

    def filter_articles(self, articles: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """
        Coordinates the complete two-stage evaluation pipeline:
        Stage 1 Selection -> Content Enrichment -> Stage 2 Synthesis -> Guardrail.

        Args:
            articles: Ingested and deduplicated articles.

        Returns:
            List of up to FINAL_ARTICLE_COUNT (default: 3) curated, synthesized articles
            (1 KR, 1 JP, and 1 most important overall).
        """
        if not articles:
            return []

        print(f"[LLM Pipeline] Stage 1: Selecting top candidate stories with country balance from {len(articles)} deduplicated articles (Stage 1 Model: {self.stage1_model_name}, Synthesis Model: {self.model_name})...")
        candidates = self.select_candidates(articles)
        kr_candidates = sum(1 for c in candidates if c.get("country") == "KR")
        jp_candidates = sum(1 for c in candidates if c.get("country") == "JP")
        print(f"[LLM Pipeline] Selected {len(candidates)} candidates ({kr_candidates} KR, {jp_candidates} JP).")

        print("[LLM Pipeline] Stage 2: Enriching candidate articles with canonical publisher URLs and lead text...")
        enriched = enrich_candidate_articles(candidates)

        print("[LLM Pipeline] Stage 3: Running deep synthesis with country balance and structured JSON...")
        final_articles = self.synthesize_articles(enriched)
        print(f"[LLM Pipeline] Deep synthesis complete: {len(final_articles)} articles produced.")

        return final_articles
