import json
from contextlib import closing, contextmanager
from urllib.parse import urlparse

import psycopg2

from agent.utils.env_configs import DATABASE
from agent.utils.stack_configs import RDB_PASSWORD, RDB_URL, RDB_USER


class PostGISClient:
    def __init__(self):
        parsed_url = urlparse(RDB_URL.removeprefix("jdbc:"))
        self.dbname = DATABASE
        self.host = parsed_url.hostname
        self.port = parsed_url.port

    def connect(self):
        return psycopg2.connect(
            options='-c idle_in_transaction_session_timeout=5min',
            dbname=self.dbname,
            user=RDB_USER,
            password=RDB_PASSWORD,
            host=self.host,
            port=self.port,
        )

    def pending_timeline_days(self, owner=None, day=None):
        """Return user-local days containing at least one unassigned point."""
        with closing(self.connect()) as connection, connection, connection.cursor() as cursor:
            cursor.execute("""
                WITH phones AS (
                    SELECT DISTINCT sp.user_id, sp.phone_id AS device_id
                    FROM timeline."smartPhone" sp
                    WHERE sp.user_id IS NOT NULL AND (%s IS NULL OR sp.user_id = %s)
                      AND EXISTS (SELECT 1 FROM public.devices d
                                  WHERE d.device_id = sp.phone_id AND d.sensor_class = 'GPSDevice')
                ), requests AS (
                    SELECT f.user_id, c.timezone, c.last_requested_at,
                           MAX(c.last_requested_at) OVER (PARTITION BY f.user_id) AS latest
                    FROM phones f LEFT JOIN public.device_date_cache c USING (device_id)
                ), owners AS (
                    -- With no timestamp, all legacy zones tie. Only a single zone is safe.
                    SELECT user_id,
                           CASE WHEN COUNT(DISTINCT timezone) = 1
                                THEN MIN(timezone) END AS zone
                    FROM requests
                    WHERE last_requested_at IS NOT DISTINCT FROM latest
                    GROUP BY user_id
                ), candidates AS (
                    SELECT DISTINCT o.user_id, o.zone, a.local_date
                    FROM owners o JOIN phones f USING (user_id)
                    JOIN public.device_available_dates a ON a.device_id = f.device_id
                        AND a.timezone = o.zone
                    WHERE (%s IS NULL OR a.local_date = %s)
                      AND a.local_date <= (CURRENT_TIMESTAMP AT TIME ZONE o.zone)::date
                )
                SELECT c.user_id, c.zone, c.local_date FROM candidates c
                WHERE EXISTS (
                    SELECT 1 FROM phones f JOIN public.trajectory_points p USING (device_id)
                    WHERE f.user_id = c.user_id AND (p.trip IS NULL OR p.trip_window_id IS NULL)
                      AND p.time >= EXTRACT(EPOCH FROM (c.local_date::timestamp AT TIME ZONE c.zone)) * 1000
                      AND p.time < EXTRACT(EPOCH FROM ((c.local_date + 1)::timestamp AT TIME ZONE c.zone)) * 1000
                )
                UNION ALL
                SELECT user_id, NULL, NULL FROM owners WHERE zone IS NULL
                ORDER BY 3 DESC NULLS FIRST, 1
            """, (owner, owner, day, day))
            return cursor.fetchall()

    def exposure_schemas(self, iris):
        """Locate registered result IRIs; metadata may precede registration."""
        from psycopg2 import sql
        schemas = {}
        with closing(self.connect()) as connection, connection, connection.cursor() as cursor:
            cursor.execute("""SELECT table_schema FROM information_schema.tables
                              WHERE table_name = 'time_series_data_iri'""")
            for (schema,) in cursor.fetchall():
                cursor.execute(sql.SQL("SELECT data_iri FROM {} WHERE data_iri = ANY(%s)").format(
                    sql.Identifier(schema, 'time_series_data_iri')), (list(iris),))
                for (iri,) in cursor.fetchall():
                    if iri in schemas:
                        raise RuntimeError('Ambiguous exposure time series registration')
                    schemas[iri] = schema
        return schemas

    def add_point_to_trip(self, point_iri: str, trip_iri: str):
        """Create the supporting database objects and store a point-trip mapping."""
        with closing(self.connect()) as connection, connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS point_to_trip (
                        point_iri VARCHAR PRIMARY KEY,
                        trip_iri VARCHAR NOT NULL UNIQUE
                    )
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO point_to_trip (point_iri, trip_iri)
                    VALUES (%s, %s)
                    ON CONFLICT (point_iri)
                    DO UPDATE SET trip_iri = EXCLUDED.trip_iri
                    """,
                    (point_iri, trip_iri),
                )

    @contextmanager
    def lock_trajectories(self, points):
        """Hold session locks until publication commits. Closing releases them on failure."""
        with closing(self.connect()) as conn, conn.cursor() as cur:
            conn.autocommit = True
            from agent.utils.coordination import acquire_points
            acquire_points(cur, points)
            yield

    def update_timeline_trips(self, assignments, window, connection):
        """Publish on the same JDBC transaction as the time series and invalidation."""
        rows = {(iri, time): trip for iri, time, trip in assignments}
        with closing(connection.createStatement()) as stmt:
            stmt.execute("""
                CREATE TEMP TABLE timeline_trip_batch (
                    point_iri text, source_time double precision, trip integer,
                    PRIMARY KEY (point_iri, source_time)
                ) ON COMMIT DROP
            """)
        with closing(connection.prepareStatement("""
                INSERT INTO timeline_trip_batch
                SELECT v->>0, (v->>1)::double precision, (v->>2)::integer
                FROM jsonb_array_elements(?::jsonb) AS v
        """)) as batch:
            records = [(iri, time, trip) for (iri, time), trip in rows.items()]
            for offset in range(0, len(records), 5000):
                batch.setString(1, json.dumps(records[offset:offset + 5000], allow_nan=False))
                batch.executeUpdate()
        with closing(connection.createStatement()) as stmt:
            stmt.execute("""
                CREATE TEMP TABLE timeline_trip_devices (
                    device_id text PRIMARY KEY, point_iri text NOT NULL UNIQUE
                ) ON COMMIT DROP
            """)
            stmt.execute("""
                INSERT INTO timeline_trip_devices
                SELECT d.device_id, public.get_point_iri(d.device_id)::text
                FROM (SELECT DISTINCT device_id::text FROM public.devices
                      WHERE sensor_class = 'GPSDevice') d
                WHERE public.get_point_iri(d.device_id)::text IN
                      (SELECT DISTINCT point_iri FROM timeline_trip_batch)
            """)
            with closing(stmt.executeQuery("""
                SELECT pg_advisory_xact_lock(hashtextextended(device_id, 0))
                FROM timeline_trip_devices ORDER BY device_id
            """)) as locks:
                while locks.next():
                    pass
        with closing(connection.prepareStatement("""
                UPDATE public.trajectory_points p SET trip = b.trip, trip_window_id = ?::uuid
                FROM timeline_trip_batch b JOIN timeline_trip_devices d
                  ON d.point_iri = b.point_iri
                WHERE p.device_id = d.device_id AND p.source_time = b.source_time
        """)) as update:
            update.setString(1, window)
            if update.executeUpdate() != len(rows):
                raise RuntimeError("Timeline points are missing; backfill the shared "
                                   "trajectory table before processing trips")


postgis_client = PostGISClient()
