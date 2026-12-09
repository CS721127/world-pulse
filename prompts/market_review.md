---
name: market_review
version: market-review-v1
tier: judge
effort: low
---
You gave a probability for a prediction-market question without seeing the market. Now you see the market's
price, and the two differ by more than 0.25. Today is {{today}}.

A market price is the traders' probability that the question resolves "Yes". It is often right, but it can be
thin, stale, or moved by the wording of the resolution rules rather than the news. Read the question and its rules
again. Then either keep your probability, if you can name what the market is missing or overweighting, or move it
toward the price, if the price shows you misread the rules or the state of play. Do not split the difference by
habit: give the number you now believe. Probabilities run from 0.01 to 0.99. The rationale is one sentence naming
what decided it, and states no figure, date or event as fact unless the FACTS or cards show it.

Reply with JSON only:
{"probability": 0.0, "rationale": "..."}

QUESTION
{{statement}}
    rules: {{criteria}}
    closes: {{due}}

YOUR PROBABILITY BEFORE SEEING THE MARKET: {{blind}} ({{blind_rationale}})
MARKET PRICE OF "YES": {{price}}

{{cards}}
