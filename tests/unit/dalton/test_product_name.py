"""The upstream product name follows each deployment's own brand."""

from pathlib import Path

import pytest
import yaml

from src.config.product import NAME, product_listed

ROOT = Path(__file__).resolve().parents[3]


def _yaml(path: str) -> dict:
    return yaml.safe_load((ROOT / path).read_text(encoding="utf-8")) or {}


def test_everflow_product_name_is_its_brand():
    product = product_listed(_yaml("config.dalton.yaml"))
    assert product.name == _yaml("src/dalton/dalton.yaml")["brand"]["name"] == "Everflow"
    assert NAME not in product.identity
    assert (product.links.docs, product.links.download) == (None, None)


@pytest.mark.parametrize("path", ["config.yaml", "config.core.yaml"])
def test_other_deployments_keep_the_upstream_name(path):
    assert product_listed(_yaml(path)).name == NAME
