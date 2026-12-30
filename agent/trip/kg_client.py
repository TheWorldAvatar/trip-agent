from agent.utils.stack_gateway import stack_clients_view
from agent.utils.stack_configs import BLAZEGRAPH_URL, STACK_OUTGOING
import uuid
import json
from py4j.java_gateway import JavaObject
import pandas as pd
from shapely import wkt
from agent.trip.utilities import wgs_to_utm_code
import requests
from urllib.parse import urlsplit
from agent.utils.env_configs import NAMESPACE
from agent.utils.query_ranges import fetch_time_series_rows
from agent.utils.store_retry import RetryRemoteStoreClient

PREFIX = 'https://www.theworldavatar.com/kg/ontoexposure/'
TRIP = PREFIX + 'Trip'
WINDOW = PREFIX + 'TripProcessingWindowID'
TIMESERIES_NAMESPACE = 'https://www.theworldavatar.com/kg/ontotimeseries/'
HAS_TIME_SERIES = TIMESERIES_NAMESPACE + 'hasTimeSeries'
HAS_TIME_CLASS = TIMESERIES_NAMESPACE + 'hasTimeClass'
SENSOR_LOGGER_APP_NAMESPACE = 'https://www.theworldavatar.com/kg/sensorloggerapp/'
ONTODEVICE_NAMESPACE = 'https://www.theworldavatar.com/kg/ontodevice/'


class KgClient():
    def __init__(self):
        self.remote_store_client = RetryRemoteStoreClient(
            stack_clients_view.RemoteStoreClient(STACK_OUTGOING, BLAZEGRAPH_URL), outgoing=True)

        # check if namespace exists, if not initialise
        r = requests.head(BLAZEGRAPH_URL)

        if r.status_code != 200:
            # get the front part of the url
            parsed_url = urlsplit(BLAZEGRAPH_URL)
            url = f"{parsed_url.scheme}://{parsed_url.netloc}" + \
                '/blazegraph/namespace'

            props = (
                f"com.bigdata.rdf.sail.namespace={NAMESPACE}\n"
                f"com.bigdata.rdf.store.AbstractTripleStore.quads=false\n"
                f"com.bigdata.rdf.store.AbstractTripleStore.axiomsClass=com.bigdata.rdf.axioms.NoAxioms\n"
            )

            r = requests.post(url, data=props, headers={
                              "Content-Type": "text/plain"})

            if r.status_code not in (200, 201):
                raise RuntimeError(
                    f"Failed to create namespace '{NAMESPACE}': {r.status_code} {r.text}")

    def get_trip(self, point_iri: str):
        query = f"""
        SELECT ?trip
        WHERE {{
            <{point_iri}> <{HAS_TIME_SERIES}> ?time_series.
            ?trip <{HAS_TIME_SERIES}> ?time_series; a <{TRIP}>.
        }}
        """
        query_results = self.remote_store_client.executeQuery(query)

        trip = None

        if not query_results.isEmpty():
            trip = query_results.getJSONObject(0).getString('trip')

        return trip

    def get_window(self, point_iri):
        query = f"""
            SELECT DISTINCT ?measure WHERE {{
                <{point_iri}> <{HAS_TIME_SERIES}> ?series .
                ?measure <{HAS_TIME_SERIES}> ?series ; a <{WINDOW}> .
            }}
        """
        rows = json.loads(self.remote_store_client.executeQuery(query).toString())
        if len(rows) > 1:
            raise RuntimeError('Multiple processing window measures on one trajectory')
        return rows[0]['measure'] if rows else None

    def instantiate_window(self):
        iri = PREFIX + 'tripProcessingWindowID/' + str(uuid.uuid4())
        self.remote_store_client.executeUpdate(f'INSERT DATA {{ <{iri}> a <{WINDOW}> }}')
        return iri

    def window_extents(self, measure, time_class):
        path = ('time:inXSDDateTime' if time_class == 'java.time.Instant'
                else 'time:inTimePosition/time:numericPosition')
        query = f"""
            PREFIX time: <http://www.w3.org/2006/time#>
            PREFIX ts: <{TIMESERIES_NAMESPACE}>
            SELECT ?window (MIN(?t) AS ?first) (MAX(?t) AS ?last) WHERE {{
                ?obs ts:observationOf <{measure}> ;
                     ts:hasResult/ts:hasValue ?window ;
                     time:hasTime/{path} ?t .
            }} GROUP BY ?window
        """
        return json.loads(self.remote_store_client.executeQuery(query).toString())

    def check_window_scope(self, measures, windows):
        """A single-point job must never replace part of a multi-device window."""
        allowed = ', '.join(f'<{iri}>' for iri in measures if iri)
        for offset in range(0, len(windows), 200):
            values = ' '.join(json.dumps(w) for w in windows[offset:offset + 200])
            query = f"""
                PREFIX ts: <{TIMESERIES_NAMESPACE}>
                SELECT ?measure WHERE {{
                    VALUES ?id {{ {values} }}
                    ?measure a <{WINDOW}> .
                    ?obs ts:observationOf ?measure ; ts:hasResult/ts:hasValue ?id .
                    FILTER (?measure NOT IN ({allowed}))
                }} LIMIT 1
            """
            if not self.remote_store_client.executeQuery(query).isEmpty():
                raise ValueError('Joint processing window requires all devices. Use the Timeline route.')

    def get_point_iris(self, user_id: str):
        """Return the distinct geolocation point IRIs belonging to a user."""
        if not user_id or any(char in user_id for char in '<>"{}|\\^`'):
            raise ValueError(
                'user_id contains characters that are not valid in an IRI')

        person_iri = 'https://w3id.org/MON/person.owl#person_' + user_id
        query = f"""
        PREFIX sensorloggerapp: <{SENSOR_LOGGER_APP_NAMESPACE}>
        PREFIX ontodevice: <{ONTODEVICE_NAMESPACE}>

        SELECT DISTINCT ?point
        WHERE {{
            <{person_iri}> sensorloggerapp:hasA/
                <https://saref.etsi.org/core/consistsOf>/
                ontodevice:hasGeoLocation ?point.
        }}
        """
        query_results = self.remote_store_client.executeQuery(query)
        parsed_results = json.loads(query_results.toString())
        return [result['point'] for result in parsed_results]

    def get_exposure_iris(self, point_iri):
        query = f"""
        SELECT DISTINCT ?result WHERE {{
            <{point_iri}> <{HAS_TIME_SERIES}> ?series .
            ?result <{HAS_TIME_SERIES}> ?series ; a <{PREFIX}ExposureResult> .
            FILTER (?result != <{point_iri}>)
        }}
        """
        rows = self.remote_store_client.executeQuery(query)
        return [row['result'] for row in json.loads(rows.toString())]

    def get_time_series_iri(self, point_iri: str):
        query = f"""
        SELECT ?time_series
        WHERE {{
            <{point_iri}> <{HAS_TIME_SERIES}> ?time_series.
        }}
        """
        query_results = self.remote_store_client.executeQuery(query, required=True)
        return query_results.getJSONObject(0).getString('time_series')

    def instantiate_trip(self):
        trip = PREFIX + 'trip/' + str(uuid.uuid4())
        query = f"""
        INSERT DATA {{<{trip}> a <{TRIP}>}}
        """
        self.remote_store_client.executeUpdate(query)
        return trip

    def get_java_time_class(self, point_iri: str):
        query = f"""
        SELECT ?time_class
        WHERE {{
            <{point_iri}> <{HAS_TIME_SERIES}>/<{HAS_TIME_CLASS}> ?time_class.
        }}
        """
        query_results = self.remote_store_client.executeQuery(query, required=True)
        return query_results.getJSONObject(0).getString('time_class')

    def get_trajectory_time_series(self, point_iri: str, lowerbound, upperbound):
        conditions = []

        if lowerbound is not None:
            if isinstance(lowerbound, JavaObject):
                condition = f""" ?timestamp >= "{lowerbound[0].toString()}"^^xsd:dateTime"""
            else:
                condition = f"""?time_number >= {lowerbound}"""
            conditions.append(condition)

        if upperbound is not None:
            if isinstance(upperbound, JavaObject):
                condition = f"""?timestamp <= "{upperbound[0].toString()}"^^xsd:dateTime"""
            else:
                condition = f"""?time_number <= {upperbound}"""
            conditions.append(condition)

        prefix = """
        PREFIX time: <http://www.w3.org/2006/time#>
        PREFIX timeseries: <https://www.theworldavatar.com/kg/ontotimeseries/>
        PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
        """
        pattern = f"""
            ?obs timeseries:observationOf <{point_iri}>;
                timeseries:hasResult/timeseries:hasValue ?val.
            OPTIONAL {{?obs time:hasTime/time:inXSDDateTime ?timestamp.}}
            OPTIONAL {{?obs time:hasTime/time:inTimePosition/time:numericPosition ?time_number.}}
        """

        def execute(query):
            result = self.remote_store_client.executeQuery(
                query, split_on_failure=True)
            return json.loads(result.toString())

        query_results_parsed = fetch_time_series_rows(
            execute, prefix, pattern, conditions)

        if len(query_results_parsed) == 0:
            return pd.DataFrame(), None, []

        timestamp_list_as_string = []
        timenumber_list_as_string = []
        lat = []
        lon = []

        for row in query_results_parsed:
            if 'timestamp' in row:
                timestamp_list_as_string.append(row['timestamp'])
            timenumber_list_as_string.append(row.get('time_number'))

            point = wkt.loads(row['val'])
            lon.append(point.x)
            lat.append(point.y)

        if timestamp_list_as_string:
            timestamps = pd.to_datetime(
                timestamp_list_as_string, format='ISO8601')
        else:
            time_number_list = [float(t) for t in timenumber_list_as_string]
            timestamps = pd.to_datetime(time_number_list, unit='s')

        utm_code = wgs_to_utm_code(lat[0], lon[0])

        # if it is not a timestamp, save to assume that it is a number
        if timestamp_list_as_string:
            time_list_for_java = self.convert_input_time_for_timeseries(
                time=timestamp_list_as_string, point_iri=point_iri)
        else:
            time_list_for_java = self.convert_input_time_for_timeseries(
                time=timenumber_list_as_string, point_iri=point_iri)

        dataframe = pd.DataFrame({
            'utc_date': timestamps,
            'lat': lat,
            'lon': lon,
            '_source_time': [float(value) if value is not None else None
                             for value in timenumber_list_as_string],
        })
        return dataframe, utm_code, time_list_for_java

    def convert_input_time_for_timeseries(self, time, point_iri: str):
        # assumes time is in seconds or milliseconds, if an exception is thrown,
        # queries the time class from KG (e.g. java.time.Instant) and use the
        # parse method to parse time into the correct Java object
        try:
            # assume epoch seconds
            if isinstance(time, list):
                return [float(t) for t in time]
            else:
                return float(time)
        except (ValueError, TypeError):
            class_name = self.get_java_time_class(point_iri)
            return stack_clients_view.TimeSeriesClientFactory.timestampFactory(class_name, time)
