# SmartBiz AI Engine

SmartBiz is currently retail-only. This AI engine workspace and all generated
training data must be used for the retail profile only. Removed verticals are
available only through the tagged pre-retail-only archive and the
archive/multi-vertical branch.

This folder is a dedicated AI-only workspace for local experimentation, training, and validation before merging the intelligence layer back into the main SmartBiz platform.

## Purpose

- Keep AI development isolated from the core platform
- Test data seeding, feature engineering, and model runs locally
- Validate forecasts and insight generation before merging
- Preserve a clean handoff path from experimentation to production

## Structure

- `src/` - AI engine source code
- `data/` - retail-only local datasets and training artifacts
- `scripts/` - operational training commands
- `.env.example` - environment references

## Local workflow

From the project root:

```bash
cd /home/bonnie/Documents/smartbiz-Ai
. .venv/bin/activate
python manage.py seed_local_training_data --business-name "Local AI Lab" --days 30 --products 3
python manage.py train_local_model --business-name "Local AI Lab" --horizon 7 --seed-if-missing
```

## Notes

- This is a development sandbox only.
- Keep the model logic separate from the main app until the AI pipeline is stable.
- Merge the validated training flow back into the platform once the behavior is proven.

## Platform integration

The Django AI forecast action uses the trusted `demand_forecast` artifact from
`data/artifacts_1m` when present. Its result appears in the AI Insights dashboard
as a forecast of units. If the artifact is unavailable, untrusted, or there is
not enough recent sales history, the existing linear-regression revenue forecast
remains the fallback. Set `AI_ENGINE_MODEL_DIR` to use another trained artifact
directory. Stock-out and churn artifacts are not yet used by the platform because
their required supplier/customer input fields are not currently available in the
platform data model.
