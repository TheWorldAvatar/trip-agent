from flask import Blueprint, request
from functools import lru_cache
from agent.jobs.store import jobs
from agent.utils.ts_client import TimeSeriesClient
from agent.utils.coordination import restart_on_refresh
from twa import agentlogging
import pandas as pd
import jwt
from jwt import PyJWKClient
from pandas._libs.tslibs.np_datetime import OutOfBoundsDatetime
from agent.trip.utilities import wgs_to_utm_code
from agent.trip.trip_detection import detect_trips, CH_TRIP_INDEX
from py4j.java_gateway import JavaObject
from agent.trip.kg_client import KgClient
from agent.utils.stack_gateway import stack_clients_view
from agent.utils.postgis_client import postgis_client
from agent.utils.env_configs import KEYCLOAK_REALM, KEYCLOAK_SERVER

logger = agentlogging.get_logger('dev')

ROUTE = "/process_trajectory"
TIMELINE_ROUTE = "/process_trajectory_for_timeline"

process_trajectory_bp = Blueprint('process_trajectory_bp', __name__)


@process_trajectory_bp.route(ROUTE, methods=['POST'])
def api():
    logger.info('Received request to process trajectory')
    iri = request.args['iri']
    upperbound = request.args.get('upperbound')
    lowerbound = request.args.get('lowerbound')

    return queue_job({'point_iris': [iri], 'lowerbound': lowerbound, 'upperbound': upperbound})


@process_trajectory_bp.route(TIMELINE_ROUTE, methods=['POST'])
def process_trajectory_for_timeline():
    """Process all trajectories owned by the authenticated Keycloak user."""
    try:
        user_id = get_authenticated_user_id(request.headers.get('Authorization'))
    except AuthenticationError as ex:
        logger.warning(str(ex))
        return str(ex), 401, {'WWW-Authenticate': 'Bearer'}

    return queue_job({
        'lowerbound': request.args.get('lowerbound'),
        'upperbound': request.args.get('upperbound'),
    }, owner_id=user_id)


def queue_job(payload, owner_id=None):
    job_id = jobs.enqueue(payload, owner_id=owner_id)
    logger.info('Queued trip job %s', job_id)
    response = {'job_id': job_id, 'status': 'queued'}
    if owner_id is not None:
        response['status_url'] = 'jobs/active'
    return response, 202


@process_trajectory_bp.route('/jobs/active', methods=['GET'])
def active_jobs():
    try:
        user_id = get_authenticated_user_id(request.headers.get('Authorization'))
    except AuthenticationError as ex:
        return {'error': str(ex)}, 401, {'WWW-Authenticate': 'Bearer'}
    public_jobs = []
    for job in jobs.active_for_owner(user_id):
        public = {key: value for key, value in job.items() if key != 'owner_id'}
        for key in ('created_at', 'started_at', 'finished_at', 'heartbeat_at'):
            if public.get(key) is not None:
                public[key] = public[key].isoformat()
        public_jobs.append(public)
    return public_jobs


class AuthenticationError(Exception):
    pass


@lru_cache(maxsize=1)
def get_keycloak_jwks_client():
    issuer = f"{KEYCLOAK_SERVER.rstrip('/')}/realms/{KEYCLOAK_REALM}"
    return PyJWKClient(f"{issuer}/protocol/openid-connect/certs")


def get_authenticated_user_id(authorization_header):
    if not authorization_header or not authorization_header.lower().startswith('bearer '):
        raise AuthenticationError('Bearer token is missing')

    token = authorization_header[7:].strip()
    if not token:
        raise AuthenticationError('Bearer token is missing')
    if not KEYCLOAK_SERVER or not KEYCLOAK_REALM:
        raise AuthenticationError('Keycloak authentication is not configured')

    issuer = f"{KEYCLOAK_SERVER.rstrip('/')}/realms/{KEYCLOAK_REALM}"
    try:
        signing_key = get_keycloak_jwks_client().get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=['RS256'],
            issuer=issuer,
            options={'require': ['exp', 'sub'], 'verify_aud': False},
        )
    except jwt.PyJWTError as ex:
        raise AuthenticationError('Invalid or expired bearer token') from ex

    user_id = claims.get('sub')
    if not isinstance(user_id, str) or not user_id.strip():
        raise AuthenticationError('Bearer token subject is missing')
    return user_id


@restart_on_refresh
def process_trajectories(point_iris, lowerbound, upperbound, participant_id,
                         kg_client=None, update_timeline_table=False, progress=None,
                         scheduled=False):
    """Detect one trajectory across several point time series and persist per point."""
    kg_client = kg_client or KgClient()
    progress = progress or (lambda stage: None)
    with postgis_client.lock_trajectories(point_iris):
        return _process_window(point_iris, lowerbound, upperbound, participant_id,
                               kg_client, update_timeline_table, progress, scheduled)


def _process_window(point_iris, lowerbound, upperbound, participant_id,
                    kg_client, update_timeline_table, progress, scheduled):
    from uuid import uuid4
    from agent.trip.windows import expand, instant

    progress('resolving_processing_windows')
    measures = {p: kg_client.get_window(p) for p in point_iris}
    classes = {p: kg_client.get_java_time_class(p) for p in point_iris}
    if set(classes.values()) - {'java.time.Instant', 'java.lang.Double'}:
        raise ValueError('Trip processing requires Instant or Double timestamps')
    extents = [row for point, measure in measures.items() if measure
               for row in kg_client.window_extents(measure, classes[point])]
    start, end, affected = expand(lowerbound, upperbound, extents)
    if affected:
        kg_client.check_window_scope(measures.values(), affected)
    window = str(uuid4())
    trajectory_frames = []

    for point_iri in point_iris:
        def bound(value):
            if value is None:
                return None
            if classes[point_iri] == 'java.lang.Double':
                return float(value)
            return kg_client.convert_input_time_for_timeseries(
                time=instant(value), point_iri=point_iri)

        point_lowerbound, point_upperbound = bound(start), bound(end)
        progress('reading_trajectory')
        logger.info('Querying time series data for %s', point_iri)
        dataframe, _, time_list_for_java = kg_client.get_trajectory_time_series(
            point_iri=point_iri,
            lowerbound=point_lowerbound,
            upperbound=point_upperbound,
        )
        if dataframe.empty:
            continue

        dataframe = dataframe.copy()
        # Instant observations are timezone-aware, epoch seconds are usually naive.
        dataframe['utc_date'] = pd.to_datetime(dataframe['utc_date'], utc=True).dt.tz_localize(None)
        dataframe['_point_iri'] = point_iri
        dataframe['_time_for_java'] = time_list_for_java
        trajectory_frames.append(dataframe)

    if not trajectory_frames:
        message = 'Time series data is empty'
        logger.error(message)
        if scheduled:
            raise RuntimeError(message)
        return message

    dataframe = pd.concat(trajectory_frames, ignore_index=True)
    dataframe = dataframe.sort_values('utc_date').reset_index(drop=True)
    utm_code = wgs_to_utm_code(dataframe.iloc[0]['lat'], dataframe.iloc[0]['lon'])

    columns = {
        "utc_date": "utc_date",
        "lat": "lat",
        "lon": "lon",
        "utm_n": "utm_n",
        "utm_e": "utm_e"
    }

    progress('detecting_trips')
    logger.info('Running trip detection code')

    try:
        detected_gps, _, _, _, _ = detect_trips(
            dataframe,
            participant_id,
            columns,
            interpolate_helper_func=None,
            code=utm_code
        )
    except Exception as ex:
        err_msg = 'Failed to run trip processing code: ' + str(ex)
        logger.error(err_msg)
        raise

    if (detected_gps.empty or len(detected_gps) != len(dataframe)
            or not detected_gps.index.sort_values().equals(dataframe.index)
            or detected_gps[CH_TRIP_INDEX].isna().any()):
        raise RuntimeError('Incomplete trip detection for processing window')
    if not detected_gps.empty and detected_gps[CH_TRIP_INDEX].eq(0).all():
        logger.warning(
            'No trips detected in %d GPS points from %s to %s. '
            'No movement segment met the trip criteria. All points have trip index 0.',
            len(detected_gps), detected_gps['utc_date'].min(), detected_gps['utc_date'].max())
    pending_writes = []
    assignments = []
    progress('uploading_trip_time_series')
    for point_iri, point_data in detected_gps.groupby('_point_iri', sort=False):
        time_series_client = TimeSeriesClient(point_iri)
        trip = kg_client.get_trip(point_iri)

        if trip is None:
            logger.info('Trip does not exist for %s, instantiating', point_iri)
            trip = kg_client.instantiate_trip()
            postgis_client.add_point_to_trip(point_iri=point_iri, trip_iri=trip)
            time_series_iri = kg_client.get_time_series_iri(point_iri)
            time_series_client.add_columns(
                time_series_iri=time_series_iri,
                data_iri=[trip],
                class_list=[stack_clients_view.java.lang.Integer.TYPE],
            )

        measure = measures[point_iri]
        if measure is None:
            measure = kg_client.instantiate_window()
            time_series_client.add_columns(
                time_series_iri=kg_client.get_time_series_iri(point_iri),
                data_iri=[measure],
                class_list=[stack_clients_view.java.lang.Class.forName('java.lang.String')])

        point_data = point_data.sort_values('utc_date')
        times = point_data['_time_for_java'].tolist()
        labels = [int(x) for x in point_data[CH_TRIP_INDEX]]
        series = time_series_client.create_time_series(
            times=times, data_iri_list=[trip, measure],
            values=[labels, [window] * len(times)])
        exposures = kg_client.get_exposure_iris(point_iri)
        pending_writes.append((point_iri, time_series_client, series, exposures, times))
        if update_timeline_table:
            for source_time, original_time, trip_index in zip(
                    point_data['_source_time'], times, labels):
                if pd.isna(source_time):
                    if isinstance(original_time, JavaObject):
                        source_time = int(original_time.toEpochMilli()) / 1000.0
                    else:
                        source_time = original_time
                assignments.append((point_iri, float(source_time), trip_index))

    progress('publishing_processing_window')
    with pending_writes[0][1].transaction() as connection:
        for point, client, series, exposures, times in pending_writes:
            if exposures:
                first, last = times[0], times[-1]
                if classes[point] == 'java.time.Instant':
                    first, last = first.toString(), last.toString()
                client.invalidate_exposures(exposures, classes[point], first, last, connection)
            client.tsclient.addTimeSeriesData(series, connection)
        if update_timeline_table:
            progress('publishing_timeline_trips')
            postgis_client.update_timeline_trips(assignments, window, connection)
    logger.info('Published window %s with %d points', window, len(detected_gps))

    return 'Added trip data'


def convert_time_series_to_dataframe(time_series, point_iri: str):
    original_time_list = time_series.getTimes()

    # convert timestamps from TWA time series into pandas timestamps
    if isinstance(original_time_list[0], JavaObject):
        timestamps = []
        # assume something like Instant
        for time in original_time_list:
            timestamps.append(pd.to_datetime(time.toString()))
    else:
        # probably epoch
        try:
            # OutOfBoundsDatetime exception might be thrown here
            pd.to_datetime(original_time_list[0], unit='s')
            timestamps = pd.to_datetime(original_time_list, unit='s')
        except OutOfBoundsDatetime:
            # assume milliseconds
            timestamps = pd.to_datetime(original_time_list, unit='ms')

    postgis_point_list = time_series.getValuesAsPoint(point_iri)

    lat, lon = zip(*[(p.getY(), p.getX()) for p in postgis_point_list])

    utm_code = wgs_to_utm_code(lat[0], lon[0])

    return pd.DataFrame({'utc_date': timestamps, 'lat': lat, 'lon': lon}), utm_code
