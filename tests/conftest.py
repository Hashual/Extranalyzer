"""Réglages communs aux tests."""
import pytest

from app import auth

# Coût réel du hachage, relevé avant l'allègement ci-dessous : tests/test_web_core.py vérifie qu'il reste élevé.
PRODUCTION_SCRYPT = dict(auth._SCRYPT)


@pytest.fixture(autouse=True, scope="session")
def _hachage_allege():
    """La plupart des tests créent une application et s'y connectent : au coût réel, scrypt occuperait la moitié de la
    durée de la suite sans rien vérifier de plus."""
    auth._SCRYPT["n"] = 16
    yield
    auth._SCRYPT.update(PRODUCTION_SCRYPT)
