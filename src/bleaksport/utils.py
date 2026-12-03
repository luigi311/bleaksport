from typing import Any

from bleaksport.models import CyclingSample, RunningSample, TrainerSample


def merged_value(
    new: RunningSample | CyclingSample | TrainerSample,
    last: RunningSample | CyclingSample | TrainerSample,
    field: str,
) -> Any:
    """Helper to merge a single field from new and last samples, preferring new if not None."""
    v_new = getattr(new, field)
    if v_new is not None:
        return v_new

    return getattr(last, field)


def merge_sensor_sample[T: RunningSample | CyclingSample](
    new: T,
    last: T | None,
    address: str | None,
) -> T:
    """Fuse partial samples and retain BLE addresses for attributed measurements."""
    update = new.model_dump(exclude_none=True)
    sources = last.source_addresses.copy() if last is not None else {}
    for field in (
        "speed_mps",
        "distance_m",
        "cadence_spm",
        "cadence_rpm",
        "stride_length_m",
        "wheel_rpm",
        "power_watts",
    ):
        if field in update:
            if address is None:
                sources.pop(field, None)
            else:
                sources[field] = address
    update["source_addresses"] = sources
    return (last if last is not None else new).model_copy(update=update)
