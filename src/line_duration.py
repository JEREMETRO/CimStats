"""Integer timing shared by full-line and direction runtime calculations."""


def frame_duration_from_time_speed(time_speed):
    return 10_000_000 * time_speed // 200


def vehicle_duration_ticks(distance, average_speed, stop_time, stop_count, frame_time_span):
    """Mirror VehicleTypeObject.CalculateDuration before any full-line rounding."""
    return ((distance * 16) // average_speed + stop_count * stop_time * 60) * frame_time_span
