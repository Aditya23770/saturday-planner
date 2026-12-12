# Saturday Planner

An agent that plans a realistic Saturday from your city, budget, time, mood and constraints, using real places, Saturday's forecast and this weekend's events, and shows its working as it goes.

Full write-up coming with the final version.

## Run locally

```bash
pip install -r requirements-dev.txt
cp .env.example .env   # add LLM_MODEL and LLM_API_KEY; without them it plans with rules only
uvicorn app.main:app --reload
pytest
```
