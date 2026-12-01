#!/usr/bin/env python3
from __future__ import annotations

from smartbiz_ai_engine.pipeline import LocalTrainingConfig, LocalTrainingPipeline


def main():
    config = LocalTrainingConfig(
        business_name="Local AI Lab",
        currency="KES",
        days=30,
        products=3,
        forecast_horizon=7,
    )
    pipeline = LocalTrainingPipeline(config)
    print(pipeline.seed())
    print(pipeline.train())


if __name__ == "__main__":
    main()
