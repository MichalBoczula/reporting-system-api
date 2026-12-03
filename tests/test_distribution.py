from importlib.metadata import distribution

import reporting_system_api


def test_distribution_includes_importable_package() -> None:
    package = distribution("reporting-system-api")

    assert package.metadata["Name"] == "reporting-system-api"
    assert reporting_system_api.__spec__ is not None
