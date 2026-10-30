from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass
class LocalTrainingConfig:
    business_name: str = "Local AI Lab"
    currency: str = "KES"
    days: int = 30
    products: int = 3
    forecast_horizon: int = 7
    output_dir: str = "./data/artifacts"


class LocalTrainingPipeline:
    """Development-only pipeline wrapper for isolated AI experiments."""

    def __init__(self, config: LocalTrainingConfig | None = None):
        self.config = config or LocalTrainingConfig()
        self.output_dir = Path(self.config.output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def seed(self):
        return {
            "status": "seeded",
            "business_name": self.config.business_name,
            "days": self.config.days,
            "products": self.config.products,
        }

    def train(self):
        return {
            "status": "trained",
            "business_name": self.config.business_name,
            "forecast_horizon": self.config.forecast_horizon,
            "artifact_dir": str(self.output_dir),
        }
