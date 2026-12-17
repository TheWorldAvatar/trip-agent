# Trip agent

## Optional Timeline scheduler

Enable only on the Timeline stack. Set
`TIMELINE_TRIP_SCHEDULER_ENABLED=true`. The default is off.

`TRIP_SCHEDULER_INTERVAL_SECONDS` defaults to 600. Each cycle can enqueue one day
for every eligible owner. `TRIP_WORKER_CONCURRENCY` defaults to 4 and limits how
many jobs run at once. Workers claim eligible manual requests before scheduled jobs.
Running jobs continue uninterrupted, and jobs for the same owner run serially.
Successful and failed job records expire 24 hours after completion or earlier
if the in-memory queue restarts.

Each `getDatesWithData` request refreshes `last_requested_at`. The scheduler uses the owner's most recently requested timezone across all GPS devices, ignoring devices without
a cache entry. If no timezone is available or different timezones tie for the
latest request, the scheduler skips that user. Each cycle includes today
and earlier local dates with unassigned points, with one outstanding job per owner.
A failed day cools down for one hour in memory. Restarts rediscover pending dates.

Scheduled runs replace the full local day's trip assignments and invalidate exposure observations for the affected trajectories within that day. The client
must recalculate exposures.

## Prerequisite

This agent makes use of the outgoing stack endpoint <https://github.com/TheWorldAvatar/stack/tree/main/stack-manager#outgoing-stack-endpoint> for querying. Therefore please make sure that time series data is retrievable at this endpoint.

It is assumed that time series data is instantiated using <https://github.com/TheWorldAvatar/stack/blob/main/stack-clients/src/main/java/com/cmclinnovations/stack/clients/timeseries/TimeSeriesRDBClient.java>.

## Environment variables

- NAMESPACE (optional, defaults to kb)
  - This namespace will be used to instantiate the new trip instance, e.g. `<http://trip> a <https://www.theworldavatar.com/kg/ontoexposure/Trip>`. Time series related triples will be instantiated in the original update endpoint used for the point time series.
- DATABASE (optional, defaults to postgres)
- KEYCLOAK_SERVER
  - Base URL of the Keycloak server, including any context path, for example `http://localhost:8080/keycloak`.
  - Required by the authenticated `process_trajectory_for_timeline` route.
- KEYCLOAK_REALM
  - Name of the Keycloak realm that issues access tokens to timeline users.
  - Required by the authenticated `process_trajectory_for_timeline` route.
- TRIP_WORKER_CONCURRENCY
  - Sets the number of parallel calculations allowed

This agent processes time series of points to produce trips and visits. It is designed to be deployed on <https://github.com/TheWorldAvatar/hd4-stack>.

## API routes

### `process_trajectory` (POST)

This route remains unauthenticated and queues processing for one point IRI supplied by the caller.

- Assuming this is spun up as a container within a stack using the this config <https://github.com/TheWorldAvatar/hd4-stack/blob/main/stack-manager/inputs/config/services/trip-agent.json>, the agent accepts requests in the following form

    ```bash
    curl -X POST http://localhost:3838/trip-agent/process_trajectory?iri=http://abc&lowerbound=123&upperbound=123
    ```

- Inputs:
    1) iri
       - This IRI should contain a time series of PostGIS points and should contain the following triple

        ```sparql
        <http://abc> <https://www.theworldavatar.com/kg/ontotimeseries/hasTimeSeries> <time_series>
        ```

    2) upperbound (optional)
       - Time filter used to query time series, maximum time in the time series will be used if not provided

    3) lowerbound (optional)
       - Time filter used to query time series, minimum time in the time series will be used if not provided

    Format for upperbound and lowerbound depends on the instantiated time series table, tested with epoch seconds/milliseconds and java.time.Instant. In principle, it should work for any Java time classes with the "parse" method, e.g. ZonedDateTime.

### `process_trajectory_for_timeline` (POST)

This route queues processing for all point trajectories belonging to the authenticated timeline user. The worker resolves point IRIs from the verified token subject when execution starts; callers do not supply an `iri` parameter. The token itself is not persisted.

The request must include the access token as a bearer credential:

```http
Authorization: Bearer <ACCESS_TOKEN>
```

Example request:

```bash
curl -X POST \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  "http://localhost:3838/trip-agent/process_trajectory_for_timeline?lowerbound=123&upperbound=456"
```

Inputs:

1. `upperbound` (optional)
   - Time filter used to query every point time series associated with the user.
2. `lowerbound` (optional)
   - Time filter used to query every point time series associated with the user.

If the user has several point IRIs, their observations are combined chronologically for trip detection. The resulting trip indices are then written back to each corresponding point time series.

## Instantiation of trips

Trip detection code is adapted from <https://github.com/TeamINTERACT/trip_detection/tree/master>.

The input should contain a time series of points:

Time | Location
-- | --
1 | POINT(1,2)
2 | POINT(3,4)
3 | POINT(5,6)
4 | POINT(7,8)

The raw data must contain at least a visit in order for the trip detection module to work (staying within an area over a certain period).

The agent will check for the existence of a trip instance, if it does not exist, it will be instantiated and share the same time series with the point time series. Only one trip instance is allowed per point time series. Existing triples before calculations:

```sparql
<http://abc> <https://www.theworldavatar.com/kg/ontotimeseries/hasTimeSeries> <time_series>
```

New triples showing trip sharing the same time series:

```sparql
PREFIX twa: <https://www.theworldavatar.com/kg/>

<trip_iri> rdf:type twa:Trip; <https://www.theworldavatar.com/kg/ontotimeseries/hasTimeSeries> <time_series>.
```

Indices of trips and visits are added to the existing point time series:

Time | Location | Trip
-- | -- | --
1 | POINT(1,2) | 0
2 | POINT(3,4) | 0
3 | POINT(5,6) | 1
4 | POINT(7,8) | 1

The subject will be either in a trip (trip != 0) or a visit (trip = 0).

## Warning

Each time the agent is called, results will be overwritten if values already exist in the time series table. Also, results are likely to change if a different time bound is used, therefore it is not recommended to execute this agent with overlapping time bounds for the same trajectory.

Ideally new set of results should be instantiated for each combination of parameters but it will quickly go out of hand given the number of parameters available in the module.

## Development guide

Use [docker-compose.yml](docker-compose.yml) to build a production image, i.e.

```bash
docker compose build
```

The config for stack manager - <https://github.com/TheWorldAvatar/hd4-stack/blob/main/stack-manager/inputs/config/services/trip-agent.json>.

Use [docker-compose-debug.yml](docker-compose-debug.yml) to build a debug version, i.e.

```bash
docker compose -f docker-compose-debug.yml build
```

and use <https://github.com/TheWorldAvatar/hd4-stack/blob/main/stack-manager/inputs/config/services/trip-agent-debug.json> to spin up the debug container. To attach using VS code, use the following config in launch.json:

```json
    {
        "name": "Python: Attach using Debugpy",
        "type": "debugpy",
        "request": "attach",
        "connect": {
            "host": "localhost",
            "port": 5678
        },
        "pathMappings": [
            {
                "localRoot": "${workspaceFolder}",
                "remoteRoot": "/app"
            }
        ]
    }
```

## Shared timeline trajectory table

Only POST /process_trajectory_for_timeline also publishes detected trip indices to public.trajectory_points. Its main purpose is to improve efficiency of timeline's GeoServer layers.

## Background trip jobs (in memory)

Both POST routes return HTTP 202 with job_id and status. Timeline submissions also
return status_url (jobs/active), relative to the POST endpoint's directory.
Poll GET /jobs/active under the same trip-agent base URL with a valid bearer token.
