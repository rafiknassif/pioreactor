# -*- coding: utf-8 -*-
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest
from msgspec import convert
from msgspec.json import decode
from msgspec.json import encode
from pioreactor import exc
from pioreactor import hardware
from pioreactor import structs
from pioreactor.background_jobs.leader.mqtt_to_db_streaming import parse_aux_od
from pioreactor.background_jobs.od_reading import start_od_reading
from pioreactor.background_jobs.od_reading import start_photodiode_od_reading
from pioreactor.config import config
from pioreactor.od_devices import register_od_device
from pioreactor.structs import ODDeviceReadings
from pioreactor.structs import ODSignal
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.whoami import get_unit_name

PRIMARY = ODSignal(name="reflectance", angle="0", scale="ratio, v1")
MEASURED = ODSignal(name="measured_reflectance", angle="180", scale="reflectance ppm")
DENSITY = ODSignal(name="density", angle="180", scale="density g/L", calibrated=True)


def _readings(values: dict[str, float]) -> ODDeviceReadings:
    return ODDeviceReadings(timestamp=current_utc_datetime(), values=values)  # type: ignore[arg-type]


@pytest.fixture
def devices(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[MagicMock, MagicMock]]:
    import pioreactor.calibrations as calibrations

    primary = MagicMock()
    primary.outputs = {"1": PRIMARY}
    primary.read.return_value = _readings({"1": 0.5})
    aux = MagicMock()
    aux.outputs = {"1": MEASURED, "3": DENSITY}
    aux.read.return_value = _readings({"1": 12.5, "3": 0.8})
    register_od_device("test_primary", lambda options, logger: primary)
    register_od_device("test_aux", lambda options, logger: aux)
    monkeypatch.setattr(
        hardware,
        "get_od_hardware_config",
        lambda *args: hardware.ODHardwareConfig(
            driver="test_primary",
            auxiliary=hardware.ODAuxiliaryConfig(driver="test_aux", options={"address": 0x69}),
        ),
    )
    monkeypatch.setattr(calibrations, "load_active_calibration", lambda device: None)
    yield primary, aux


def _start(experiment: str, interval: float | None = 1_000.0):
    return start_od_reading(unit=get_unit_name(), experiment=experiment, interval=interval)


def test_auxiliary_config_rejects_photodiodes_and_duplicate_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    for data, message in [
        ({"driver": "photodiodes", "auxiliary": {"driver": "photodiodes"}}, "only be the primary"),
        ({"driver": "probe", "auxiliary": {"driver": "probe"}}, "different driver"),
    ]:
        monkeypatch.setattr(hardware, "get_layered_mod_config", lambda mod, data=data: data)
        with pytest.raises(exc.HardwareError, match=message):
            hardware.get_od_hardware_config()


def test_auxiliary_config_parses_and_defaults_to_none() -> None:
    parsed = convert(
        {"driver": "photodiodes", "auxiliary": {"driver": "turbidvision", "options": {"signals": ["a"]}}},
        type=hardware.ODHardwareConfig,
    )
    assert parsed.auxiliary == hardware.ODAuxiliaryConfig(driver="turbidvision", options={"signals": ["a"]})
    assert convert({"driver": "photodiodes"}, type=hardware.ODHardwareConfig).auxiliary is None


def test_auxiliary_readings_publish_beside_primary(devices: tuple[MagicMock, MagicMock]) -> None:
    primary, aux = devices
    with _start("aux_publishes") as job:
        assert job.auxiliary is not None and job.auxiliary.running
        assert job.aux_source == "test_aux"
        aux.start.assert_called_once()

        job.record()
        readings = job.auxiliary.poll() or job.aux_ods
        assert readings is not None

        assert job.ods is not None and set(job.ods.ods) == {"1"}
        assert job.ods.ods["1"].od == 0.5
        assert job.aux_ods is not None
        assert set(job.aux_ods.ods) == {"1", "3"}
        measured = job.aux_ods.ods["1"]
        assert (measured.od, measured.signal, measured.source, measured.angle) == (
            12.5,
            "measured_reflectance",
            "test_aux",
            "180",
        )
        assert measured.calibrated == 0
        assert job.aux_ods.ods["3"].calibrated == 1
        assert job.aux_od3 == job.aux_ods.ods["3"]


def test_auxiliary_values_are_never_calibrated(
    devices: tuple[MagicMock, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    import pioreactor.calibrations as calibrations

    lookups: list[str] = []
    monkeypatch.setattr(calibrations, "load_active_calibration", lambda device: lookups.append(device))
    with _start("aux_uncalibrated") as job:
        assert job.auxiliary is not None
        job.auxiliary.poll()
    assert not any("test_aux" in device for device in lookups)


def test_auxiliary_start_failure_keeps_primary_running(devices: tuple[MagicMock, MagicMock]) -> None:
    _, aux = devices
    aux.start.side_effect = OSError("no probe")
    with _start("aux_start_fails") as job:
        assert job.state == job.READY
        assert job.auxiliary is not None and not job.auxiliary.running
        assert job.auxiliary.poll() is None
        assert job.record() is not None
        aux.close.assert_called()


def test_auxiliary_read_failure_keeps_primary_running(devices: tuple[MagicMock, MagicMock]) -> None:
    _, aux = devices
    aux.read.side_effect = OSError("bus error")
    with _start("aux_read_fails") as job:
        assert job.auxiliary is not None
        assert job.auxiliary.poll() is None
        assert job.record() is not None
        assert job.aux_ods is None

        aux.read.side_effect = None
        assert job.auxiliary.poll() is not None
        assert job.aux_ods is not None


def test_auxiliary_follows_job_lifecycle(devices: tuple[MagicMock, MagicMock]) -> None:
    _, aux = devices
    with _start("aux_lifecycle") as job:
        assert job.auxiliary is not None
        job.set_state(job.SLEEPING)
        aux.pause.assert_called_once()
        assert job.auxiliary.poll() is None
        job.set_state(job.READY)
        assert aux.start.call_count == 2
        assert job.auxiliary.poll() is not None
    aux.close.assert_called_once()


def test_manual_sampling_does_not_attach_auxiliary(devices: tuple[MagicMock, MagicMock]) -> None:
    _, aux = devices
    with _start("aux_manual", interval=None) as job:
        assert job.auxiliary is None
    aux.start.assert_not_called()


def test_photodiode_primary_with_auxiliary(
    devices: tuple[MagicMock, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, aux = devices
    monkeypatch.setattr(
        hardware,
        "get_od_hardware_config",
        lambda *args: hardware.ODHardwareConfig(
            driver="photodiodes", auxiliary=hardware.ODAuxiliaryConfig(driver="test_aux")
        ),
    )
    with _start("aux_photodiodes") as job:
        assert job.source == "photodiodes"
        assert job.auxiliary is not None and job.auxiliary.running
        assert job.auxiliary.poll() is not None
        assert job.aux_ods is not None and job.aux_ods.ods["1"].signal == "measured_reflectance"


def test_protocol_entry_points_never_attach_auxiliary(
    devices: tuple[MagicMock, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, aux = devices
    monkeypatch.setattr(
        hardware,
        "get_od_hardware_config",
        lambda *args: hardware.ODHardwareConfig(
            driver="photodiodes", auxiliary=hardware.ODAuxiliaryConfig(driver="test_aux")
        ),
    )
    with start_photodiode_od_reading(
        dict(config.items("od_config.photodiode_channel")),
        interval=None,
        fake_data=True,
        unit=get_unit_name(),
        experiment="aux_protocol",
    ) as job:
        assert job.auxiliary is None
    aux.start.assert_not_called()


def test_parse_aux_od_round_trip() -> None:
    reading = structs.AuxODReading(
        timestamp=current_utc_datetime(),
        od=12.5,
        channel="1",
        angle="180",
        calibrated=0,
        source="turbidvision",
        signal="measured_reflectance",
    )
    row = parse_aux_od("pioreactor/unit1/exp1/od_reading/aux_od1", encode(reading))
    assert row["experiment"] == "exp1"
    assert row["pioreactor_unit"] == "unit1"
    assert (row["od_reading"], row["angle"], row["channel"], row["calibrated"]) == (12.5, 180, 1, 0)
    assert (row["source"], row["signal"]) == ("turbidvision", "measured_reflectance")
    assert decode(encode(reading), type=structs.ODReading).od == 12.5


def test_packaged_chart_descriptors_parse_with_auxiliary_overlays() -> None:
    from pathlib import Path

    from msgspec.yaml import decode as yaml_decode

    root = Path(__file__).resolve().parents[2]
    charts = root / "packaging/shared-assets/pioreactor/ui/charts"
    upcoming = root / "core/update_scripts/upcoming"
    descriptors = {
        path.name: yaml_decode(path.read_bytes(), type=structs.ChartDescriptor)
        for path in sorted(charts.glob("*.yaml"))
    }
    normalized = descriptors["04_normalized_od.yaml"].overlays
    growth = descriptors["01_implied_growth_rate.yaml"].overlays
    assert [(o.label, o.data_source, o.channels) for o in normalized] == [("TVP", "aux_od_readings", [2])]
    assert [(o.label, o.data_source, o.channels) for o in growth] == [("TVP", "aux_od_readings", [3])]
    assert descriptors["11_tvp_optical_density.yaml"].title == "TVP Optical Density"
    # The update ships the same descriptors it installs.
    for name in (
        "01_implied_growth_rate.yaml",
        "04_normalized_od.yaml",
        "11_tvp_optical_density.yaml",
        "12_tvp_density.yaml",
    ):
        assert (upcoming / name).read_text() == (charts / name).read_text(), name
