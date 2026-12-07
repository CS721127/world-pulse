"""Source registry: every active source, in one list.

Fields
  key          stable identifier, used everywhere else
  name         display name
  tier         official | journal | filing | media | aggregator | community
  domain       domain hint (one of DOMAINS); a hint for curation, not a rule
  method       "rss" or "api:<function name in fetch.py>"
  url          feed or API endpoint
  options      fetch options: paged (max pages for ?paged=N backfill),
               filter (keyword list applied to title + summary), ...
  reference    True for the reference outlets that stand for "mainstream coverage"

Sources tried and left out (docs/IMPLEMENTATION_PLAN_M0_M1.md section 6.2):
Anthropic (no feed, news index is client-rendered), Meta AI blog (400 to
automated clients; the Meta newsroom feed is used instead), Fierce Biotech and
MobiHealthNews (403), Metaculus (needs a token).
"""
from __future__ import annotations

DOMAINS = ["AI Technology", "AI Finance & Investment", "Medical AI", "General"]

TECH, FIN, MED, GEN = DOMAINS

# Words that mark an item as AI-related, for sources that need filtering.
AI_TERMS = [
    "artificial intelligence", " ai ", " ai,", " ai.", " ai-", "ai's", "(ai)", "a.i.",
    "machine learning", "deep learning", "neural network", "large language model",
    "language model", "llm", "generative", "chatbot", "gpt", "transformer",
    "foundation model", "computer vision", "natural language processing", "nlp",
    "openai", "anthropic", "claude", "gemini", "deepmind", "nvidia", "copilot",
    "agentic", "ai agent", "algorithm",
]

GITHUB_REPOS = {
    "transformers": "huggingface/transformers",
    "diffusers": "huggingface/diffusers",  # pytorch/pytorch's feed is all CI tags; left out
    "ollama": "ollama/ollama",
    "vllm": "vllm-project/vllm",
}


def _src(key, name, tier, domain, method, url, reference=False, **options):
    return {
        "key": key, "name": name, "tier": tier, "domain": domain, "method": method,
        "url": url, "reference": reference, "options": options,
    }


SOURCES: list[dict] = [
    # ------------------------------------------------------------ AI Technology
    _src("hf_papers", "Hugging Face Daily Papers", "aggregator", TECH, "api:hf_papers",
         "https://huggingface.co/api/daily_papers"),
    _src("openai", "OpenAI News", "official", TECH, "rss", "https://openai.com/news/rss.xml"),
    _src("google_ai", "Google AI Blog", "official", TECH, "rss", "https://blog.google/technology/ai/rss/"),
    _src("deepmind", "Google DeepMind Blog", "official", TECH, "rss", "https://deepmind.google/blog/rss.xml"),
    _src("meta_news", "Meta Newsroom", "official", TECH, "rss", "https://about.fb.com/news/feed/", paged=4),
    _src("msr", "Microsoft Research", "official", TECH, "rss",
         "https://www.microsoft.com/en-us/research/feed/", paged=6),
    _src("nvidia_blog", "NVIDIA Blog", "official", TECH, "rss", "https://blogs.nvidia.com/feed/", paged=6),
    _src("import_ai", "Import AI", "media", TECH, "rss", "https://importai.substack.com/feed"),
    *[
        _src(f"gh_{short}", f"GitHub releases: {repo}", "official", TECH, "rss",
             f"https://github.com/{repo}/releases.atom", repo=repo, alt=["api:gh_releases"])
        for short, repo in GITHUB_REPOS.items()
    ],
    _src("hn", "Hacker News", "community", TECH, "api:hn",
         "https://hn.algolia.com/api/v1/search_by_date",
         min_points=30, min_points_any=400),
    _src("tc_ai", "TechCrunch AI", "media", TECH, "rss",
         "https://techcrunch.com/category/artificial-intelligence/feed/", paged=10),
    _src("verge_ai", "The Verge AI", "media", TECH, "rss",
         "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
    _src("ars_ai", "Ars Technica AI", "media", TECH, "rss", "https://arstechnica.com/ai/feed/", paged=6),
    _src("mit_tr", "MIT Technology Review", "media", TECH, "rss", "https://www.technologyreview.com/feed/",
         paged=4),
    _src("techmeme", "Techmeme", "aggregator", TECH, "rss", "https://www.techmeme.com/feed.xml",
         reference=True),
    # -------------------------------------------------- AI Finance & Investment
    _src("tc_venture", "TechCrunch Venture", "media", FIN, "rss",
         "https://techcrunch.com/category/venture/feed/", paged=10),
    _src("crunchbase", "Crunchbase News", "media", FIN, "rss", "https://news.crunchbase.com/feed/", paged=6),
    # CNBC refuses Claude Code cloud addresses ("Access Denied" from its CDN, both feed URLs; 2026-12-06):
    # kept for its history, no longer fetched. WSJ Technology takes its place as a reference outlet.
    {**_src("cnbc_tech", "CNBC Technology", "media", FIN, "rss",
            "https://www.cnbc.com/id/19854910/device/rss/rss.html", reference=True), "active": False},
    _src("wsj_tech", "WSJ Technology", "media", FIN, "rss",
         "https://feeds.content.dowjones.io/public/rss/RSSWSJD", reference=True),
    _src("nvidia_news", "NVIDIA Newsroom", "official", FIN, "rss", "https://nvidianews.nvidia.com/releases.xml"),
    _src("sec_s1", "SEC EDGAR S-1 / F-1 filings", "filing", FIN, "api:sec_filings",
         "https://www.sec.gov/cgi-bin/browse-edgar", forms=["S-1", "F-1"]),
    # --------------------------------------------------------------- Medical AI
    _src("fda", "FDA Press Releases", "official", MED, "rss",
         "https://www.fda.gov/about-fda/contact-fda/stay-informed/rss-feeds/press-releases/rss.xml"),
    _src("nejm_ai", "NEJM AI", "journal", MED, "rss",
         "https://ai.nejm.org/action/showFeed?type=etoc&feed=rss&jc=ai"),
    _src("npj_dm", "npj Digital Medicine", "journal", MED, "rss", "https://www.nature.com/npjdigitalmed.rss"),
    _src("nat_med", "Nature Medicine", "journal", MED, "rss", "https://www.nature.com/nm.rss"),
    _src("medrxiv", "medRxiv", "journal", MED, "api:medrxiv", "https://api.biorxiv.org/details/medrxiv",
         filter=AI_TERMS),
    _src("pubmed", "PubMed (AI in major journals)", "journal", MED, "api:pubmed",
         "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"),
    _src("stat", "STAT News", "media", MED, "rss", "https://www.statnews.com/feed/", paged=8,
         reference=True),
    _src("fierce_hc", "Fierce Healthcare", "media", MED, "rss", "https://www.fiercehealthcare.com/rss/xml"),
    # ------------------------------------------------------------------ General
    _src("fed", "Federal Reserve Press", "official", GEN, "rss",
         "https://www.federalreserve.gov/feeds/press_all.xml"),
    _src("fedreg", "Federal Register (AI terms)", "official", GEN, "api:fedreg",
         "https://www.federalregister.gov/api/v1/documents.json"),
    _src("nature", "Nature", "journal", GEN, "rss", "https://www.nature.com/nature.rss"),
    _src("science", "Science News", "media", GEN, "rss", "https://www.science.org/rss/news_current.xml"),
    _src("bbc_biz", "BBC Business", "media", GEN, "rss", "https://feeds.bbci.co.uk/news/business/rss.xml",
         reference=True),
    _src("bbc_tech", "BBC Technology", "media", GEN, "rss",
         "https://feeds.bbci.co.uk/news/technology/rss.xml", reference=True),
    _src("bbc_world", "BBC World", "media", GEN, "rss", "https://feeds.bbci.co.uk/news/world/rss.xml",
         reference=True),
]

BY_KEY = {s["key"]: s for s in SOURCES}
assert len(BY_KEY) == len(SOURCES), "duplicate source key"
