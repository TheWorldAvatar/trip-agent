from twa import agentlogging
from contextlib import contextmanager
from agent.utils.stack_gateway import stack_clients_view
from agent.utils.stack_configs import RDB_USER, RDB_URL, RDB_PASSWORD, STACK_OUTGOING

logger = agentlogging.get_logger('dev')


class TimeSeriesException(Exception):
    """Raise in case of exception when using the TimeSeriesClient."""


class TimeSeriesClient:

    def __init__(self, point_iri):
        try:
            self.tsclient = stack_clients_view.TimeSeriesClientFactory.getInstance(
                [STACK_OUTGOING], [point_iri])

            self.rdb_remote_client = stack_clients_view.RemoteRDBStoreClient(
                RDB_URL, RDB_USER, RDB_PASSWORD)
        except Exception as ex:
            logger.error("Unable to initialise TimeSeriesClient.")
            raise TimeSeriesException(
                "Unable to initialise TimeSeriesClient.") from ex

    @contextmanager
    def connect(self):
        """
        Create context manager for RDB connection using getConnection method of Java
        TimeSeries client (i.e. to ensure connection is closed after use)
        """
        conn = None
        try:
            conn = self.rdb_remote_client.getConnection()
            statement = conn.createStatement()
            try:
                statement.execute("SET idle_in_transaction_session_timeout = '5min'")
            finally:
                statement.close()
            yield conn
        finally:
            if conn is not None:
                conn.close()

    @staticmethod
    def create_time_series(times: list, data_iri_list: list, values: list):
        """
        Create Java TimeSeries object

        Arguments:
            times (list): List of time stamps
            dataIRIs (list): List of dataIRIs
            values (list): List of list of values per dataIRI     
        """
        try:
            timeseries = stack_clients_view.TimeSeries(
                times, data_iri_list, values)
        except Exception as ex:
            logger.error("Unable to create TimeSeries object.")
            raise TimeSeriesException("Unable to create timeseries.") from ex

        return timeseries

    @contextmanager
    def transaction(self):
        with self.connect() as conn:
            conn.setAutoCommit(False)
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def invalidate_exposures(self, iris, time_class, lower, upper, conn):
        """Only the Ontop implementation restricts deletion to an individual data IRI."""
        if not iris:
            return
        from agent.utils.postgis_client import postgis_client
        if time_class == 'java.time.Instant':
            start = stack_clients_view.java.time.Instant.parse(lower)
            end = stack_clients_view.java.time.Instant.parse(upper)
        elif time_class == 'java.lang.Double':
            from agent.trip.windows import seconds
            start, end = float(seconds(lower)), float(seconds(upper))
        else:
            raise ValueError('Unsupported exposure time class: ' + time_class)
        client = stack_clients_view.TimeSeriesRDBClientOntop(
            stack_clients_view.java.lang.Class.forName(time_class))
        for iri, schema in postgis_client.exposure_schemas(iris).items():
            client.setSchema(schema)
            client.deleteRows(iri, start, end, conn)

    def add_time_series(self, time_series):
        with self.connect() as conn:
            self.tsclient.addTimeSeriesData(time_series, conn)
        logger.info('Uploaded time series data')

    def get_time_series(self, data_iri_list: list, lowerbound=None, upperbound=None):
        with self.connect() as conn:
            time_series = self.tsclient.getTimeSeriesWithinBounds(
                data_iri_list, lowerbound, upperbound, conn)
        return time_series

    def add_columns(self, time_series_iri, data_iri: list, class_list: list):
        with self.connect() as conn:
            self.tsclient.addColumnsToExistingTimeSeries(
                time_series_iri, data_iri, class_list, None, conn)
        logger.info('Added new columns')
