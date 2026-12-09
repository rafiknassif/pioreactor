# -*- coding: utf-8 -*-
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest
from msgspec import convert
from pioreactor import exc
from pioreactor import hardware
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
        {"driver": "photodiodes", "auxiliary": {"driver": "probe", "options": {"signals": ["a"]}}},
        type=hardware.ODHardwareConfig,
    )
    assert parsed.auxiliary == hardware.ODAuxiliaryConfig(driver="probe", options={"signals": ["a"]})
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


def test_chart_overlay_files_extend_existing_charts(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pioreactor.web import api

    charts = tmp_path / "ui" / "charts"
    overlays = tmp_path / "plugins" / "ui" / "chart_overlays"
    charts.mkdir(parents=True)
    overlays.mkdir(parents=True)
    (charts / "04_normalized_od.yaml").write_text(
        "chart_key: normalized_od\n"
        "data_source: od_readings_filtered\n"
        "title: Normalized OD\n"
        "source: app\n"
        "payload_key: od_filtered\n"
        "y_axis_label: Current OD / initial OD\n"
    )
    (overlays / "probe_normalized_od.yaml").write_text(
        "chart_key: normalized_od\n"
        "label: Probe\n"
        "color: '#D17703'\n"
        "data_source: probe_readings\n"
        "channels: [2]\n"
        "mqtt_topic: od_reading/aux_od2\n"
        "payload_key: od\n"
    )
    (overlays / "orphan.yaml").write_text(
        "chart_key: missing_chart\nlabel: Probe\ndata_source: probe_readings\npayload_key: od\n"
    )
    monkeypatch.setattr(api, "get_dot_pioreactor_path", lambda: tmp_path)

    descriptors = {d.chart_key: d for d in api.load_chart_descriptors()}

    assert list(descriptors) == ["normalized_od"]
    (overlay,) = descriptors["normalized_od"].overlays
    assert (overlay.label, overlay.data_source, overlay.channels, overlay.color) == (
        "Probe",
        "probe_readings",
        [2],
        "#D17703",
    )


def _message(payload: bytes) -> MagicMock:
    message = MagicMock()
    message.payload = payload
    return message


def _drain(job) -> None:
    job._aux_hook_executor.submit(lambda: None).result(timeout=5)


@pytest.fixture
def detectable(devices: tuple[MagicMock, MagicMock], monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    from pioreactor import od_devices

    _, aux = devices
    detector = MagicMock(return_value=True)
    register_od_device("test_aux", lambda options, logger: aux, auto_detect=detector)
    monkeypatch.setattr(
        hardware, "get_od_hardware_config", lambda *args: hardware.ODHardwareConfig(driver="test_primary")
    )
    yield detector
    od_devices._detectors.pop("test_aux", None)


def test_auxiliary_none_parses() -> None:
    parsed = convert({"driver": "photodiodes", "auxiliary": "none"}, type=hardware.ODHardwareConfig)
    assert parsed.auxiliary == "none"


def test_detected_device_attaches_without_config(
    devices: tuple[MagicMock, MagicMock], detectable: MagicMock
) -> None:
    _, aux = devices
    with _start("aux_detected") as job:
        assert job.auxiliary is not None and job.auxiliary.running
        assert job.aux_source == "test_aux"
    detectable.assert_called_once()


def test_auxiliary_none_disables_detection(
    devices: tuple[MagicMock, MagicMock], detectable: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, aux = devices
    monkeypatch.setattr(
        hardware,
        "get_od_hardware_config",
        lambda *args: hardware.ODHardwareConfig(driver="test_primary", auxiliary="none"),
    )
    with _start("aux_disabled") as job:
        assert job.auxiliary is None
    detectable.assert_not_called()
    aux.start.assert_not_called()


def test_absent_device_and_failing_detector_attach_nothing(
    devices: tuple[MagicMock, MagicMock], detectable: MagicMock
) -> None:
    for behaviour in ({"return_value": False}, {"side_effect": OSError("no bus")}):
        detectable.reset_mock(return_value=True, side_effect=True)
        detectable.configure_mock(**behaviour)
        with _start("aux_absent") as job:
            assert job.auxiliary is None
            assert job.record() is not None


def test_manual_sampling_never_detects(devices: tuple[MagicMock, MagicMock], detectable: MagicMock) -> None:
    with _start("aux_manual_detect", interval=None) as job:
        assert job.auxiliary is None
    detectable.assert_not_called()


def test_auxiliary_receives_unit_and_experiment(devices: tuple[MagicMock, MagicMock]) -> None:
    _, aux = devices
    with _start("aux_context"):
        aux.set_context.assert_called_once_with(get_unit_name(), "aux_context")


def test_normalization_follows_growth_rate_state(devices: tuple[MagicMock, MagicMock]) -> None:
    _, aux = devices
    with _start("aux_growth") as job:
        job._on_growth_rate_state(_message(b"ready"))
        _drain(job)
        aux.begin_normalization.assert_called_once()

        # A restart of the device re-applies the growth session.
        job.set_state(job.SLEEPING)
        job.set_state(job.READY)
        assert aux.begin_normalization.call_count == 2

        job._on_growth_rate_state(_message(b"sleeping"))
        _drain(job)
        aux.end_normalization.assert_not_called()

        job._on_growth_rate_state(_message(b"disconnected"))
        job._on_growth_rate_state(_message(b"lost"))
        _drain(job)
        aux.end_normalization.assert_called_once()

        job._on_growth_rate_cache_cleared(_message(b""))
        _drain(job)
        aux.clear_normalization.assert_called_once()


def test_od_blank_hook_takes_and_clears_the_auxiliary_blank(devices: tuple[MagicMock, MagicMock]) -> None:
    from pioreactor.od_devices import blank_auxiliary_od_device

    _, aux = devices
    logger = MagicMock()
    blank_auxiliary_od_device("unit1", "exp1", logger)
    aux.set_context.assert_called_with("unit1", "exp1")
    aux.take_blank.assert_called_once()
    aux.clear_blank.assert_not_called()
    assert aux.start.call_count == 1 and aux.close.call_count == 1

    blank_auxiliary_od_device("unit1", "exp1", logger, clear=True)
    aux.clear_blank.assert_called_once()
    assert aux.close.call_count == 2

    aux.take_blank.side_effect = RuntimeError("reference exists")
    blank_auxiliary_od_device("unit1", "exp1", logger)
    assert aux.close.call_count == 3
    assert "reference exists" in logger.error.call_args.args[0]


def test_failing_hooks_never_stop_the_primary(devices: tuple[MagicMock, MagicMock]) -> None:
    _, aux = devices
    for hook in ("begin_normalization", "end_normalization", "clear_normalization"):
        getattr(aux, hook).side_effect = OSError("bus error")
    with _start("aux_hooks_fail") as job:
        job._on_growth_rate_state(_message(b"ready"))
        job._on_growth_rate_state(_message(b"disconnected"))
        job._on_growth_rate_cache_cleared(_message(b""))
        _drain(job)
        assert job.state == job.READY
        assert job.record() is not None
        assert job.auxiliary is not None and job.auxiliary.poll() is not None


def test_partial_auxiliary_readings_publish_only_present_channels(
    devices: tuple[MagicMock, MagicMock],
) -> None:
    _, aux = devices
    aux.read.return_value = _readings({"1": 12.5})
    with _start("aux_partial") as job:
        assert job.auxiliary is not None and job.auxiliary.poll() is not None
        assert job.aux_ods is not None and set(job.aux_ods.ods) == {"1"}
        assert job.aux_od3 is None
