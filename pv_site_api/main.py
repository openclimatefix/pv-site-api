"""Main API Routes"""

import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional, Union

import grpc
import pandas as pd
import sentry_sdk
import structlog
from apitally.fastapi import ApitallyMiddleware
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, Response
from pvlib import irradiance, location, pvsystem
from pvsite_datamodel.pydantic_models import GenerationSum, PVSiteEditMetadata
from pvsite_datamodel.read.site import get_site_by_uuid
from pvsite_datamodel.read.status import get_latest_status
from pvsite_datamodel.read.user import get_user_by_email
from pvsite_datamodel.write.generation import insert_generation_values
from pvsite_datamodel.write.user_and_site import (
    create_site,
    edit_site,
    remove_site_from_site_group,
    set_site_to_inactive_if_not_in_site_group,
)
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from sqlalchemy.orm import Session

import pv_site_api

from ._db_helpers import (
    check_user_has_access_to_site,
    check_user_has_access_to_sites,
    does_site_exist,
    get_forecasts_by_sites,
    get_generation_by_sites,
    get_sites_by_uuids,
    get_sites_from_user,
    site_to_pydantic,
)
from .auth import Auth
from .cache import cache_response
from .dataplatform_client import (
    DataPlatformClient,
    get_dataplatform_client,
    get_dataplatform_target,
)
from .fake import (
    fake_site_uuid,
    make_fake_forecast,
    make_fake_pv_generation,
    make_fake_site,
    make_fake_status,
)
from .pydantic_models import (
    ClearskyEstimate,
    Forecast,
    MultiplePVActual,
    MultipleSitePVActualCompact,
    PVSiteAPIStatus,
    PVSiteInputMetadata,
    PVSiteMetadata,
    PVSites,
)
from .redoc_theme import get_redoc_html_with_theme
from .session import get_session
from .utils import format_latitude_longitude, get_yesterday_midnight

load_dotenv()

logger = structlog.stdlib.get_logger()


# Routes with no useful performance data: docs, assets and status checks.
UNTRACED_PATHS = {
    "/",
    "/api_status",
    "/favicon.ico",
    "/docs",
    "/swagger",
    "/openapi.json",
    "/QUARTZSOLAR_LOGO_SECONDARY_BLACK_1.png",
}


def traces_sampler(sampling_context):
    """
    Filter tracing for sentry logs.

    Examine provided context data (including parent decision, if any)
    along with anything in the global namespace to compute the sample rate
    or sampling decision for this transaction
    """
    scope = sampling_context.get("asgi_scope") or {}

    if os.getenv("ENVIRONMENT") == "local":
        return 0.0
    elif scope.get("method") == "OPTIONS" or scope.get("path") in UNTRACED_PATHS:
        return 0.0
    elif "error" in sampling_context["transaction_context"]["name"]:
        # These are important - take a big sample
        return 1.0
    elif sampling_context["parent_sampled"] is True:
        # These aren't something worth tracking - drop all transactions like this
        return 0.0
    else:
        # Default sample rate
        return 0.05


def is_fake():
    return int(os.environ.get("FAKE", 0))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Open a single long-lived Data Platform gRPC channel for the app's lifetime."""
    channel = grpc.aio.insecure_channel(get_dataplatform_target())
    dp_client = DataPlatformClient(channel)
    app.dependency_overrides[get_dataplatform_client] = lambda: dp_client

    yield

    await dp_client.close()


sentry_sdk.init(
    dsn=os.getenv("SENTRY_DSN"),
    environment=os.getenv("ENVIRONMENT", "local"),
    traces_sampler=traces_sampler,
    # Per-middleware spans (and one per send/receive through each) were most of
    # this project's span quota on sentry-sdk 1.x. Off by default since 2.48;
    # set explicitly so a future default change can't bring them back.
    integrations=[
        StarletteIntegration(middleware_spans=False),
        FastApiIntegration(middleware_spans=False),
    ],
)
sentry_sdk.set_tag("app_name", "quartz-solar-api-site")
sentry_sdk.set_tag("app_version", pv_site_api.__version__)

app = FastAPI(docs_url="/swagger", redoc_url=None, lifespan=lifespan)

title = "Quartz PV Site API"

folder = os.path.dirname(os.path.abspath(__file__))
description = """
The Quartz Solar PV Site API generates site-specific pv forecasts for users.

This API allows users to access forecasts and actual generation data for their sites. 
It also allows users to create new sites and update the actual generation data for their sites. 
You'll find more detailed information for each API route in
the documentation below.

This API is built with [FastAPI](https://fastapi.tiangolo.com/), offering 
users the options to both try API routes with the
[`/swagger`](https://api-site.quartz.solar/swagger) UI
and read the [`/docs`](https://api-site.quartz.solar/docs) with the sleeker 
Redocs layout. The information is the same in both places.

And if you're interested in contributing to our open source project, you can
get started by going to our [OCF Github](https://github.com/openclimatefix)
page and checking out our list of good first issues. 

If you have any further questions, please don't hesitate to get in touch.
"""

origins = os.getenv("ORIGINS", "*").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

apitally_client_id = os.getenv("APITALLY_CLIENT_ID")

if apitally_client_id:
    app.add_middleware(
        ApitallyMiddleware,
        client_id=apitally_client_id,
        env=os.getenv("APITALLY_ENVIRONMENT", "local"),
        enable_request_logging=True,
    )

auth = Auth(
    domain=os.getenv("AUTH0_DOMAIN"),
    api_audience=os.getenv("AUTH0_API_AUDIENCE"),
    algorithm=os.getenv("AUTH0_ALGORITHM"),
)

route_tags = [
    {
        "name": "Sites",
        "description": "Routes for getting and posting site information.",
    },
    {
        "name": "Forecast",
        "description": "Routes for fetching forecast power values.",
    },
    {
        "name": "Generation",
        "description": "Routes for fetching generation power values.",
    },
    {
        "name": "API Information",
        "description": "Routes pertaining to the usage and status of the API.",
    },
]

# name the api
# test that the routes are there on swagger
# Following on from #1 now will be good to set out models
# User story
# get list of sites using 'get_sites'
# for each site get the forecast using 'get_forecast'
# Could look at 'get_forecast_metadata' to see when this forecast is made
# get_sites: Clients get the site id that are available to them


@app.middleware("http")
async def add_process_time_header(request: Request, call_next):
    """Add process time into response object header"""
    start_time = time.time()
    response = await call_next(request)
    process_time = str(time.time() - start_time)
    logger.debug(f"Process Time {process_time} {request.url}")
    response.headers["X-Process-Time"] = process_time

    return response


@app.get("/sites", response_model=PVSites, tags=["Sites"])
def get_sites(
    session: Session = Depends(get_session),
    auth: dict = Depends(auth),
    latitude_longitude_max: Optional[str] = None,
    latitude_longitude_min: Optional[str] = None,
):
    """
    ### This route returns a list of the user's PV Sites with metadata for each site.

    **latitude_longitude_max** and **latitude_longitude_min** are optional parameters
    that can be used to filter the sites returned by latitude and longitude.
    The format of these parameters is a comma separated string of latitude and longitude values.
    For example to get sites in the UK you could use
    `latitude_longitude_max=60,0` and `latitude_longitude_min=50,-10`

    """

    if is_fake():
        return make_fake_site()

    user = get_user_by_email(session=session, email=auth["https://openclimatefix.org/email"])

    lat_lon_limits = format_latitude_longitude(
        latitude_longitude_max=latitude_longitude_max, latitude_longitude_min=latitude_longitude_min
    )

    sites = get_sites_from_user(
        lat_lon_limits=lat_lon_limits,
        session=session,
        user=user,
    )

    # only select active sites
    sites = [site for site in sites if site.active]

    logger.debug(f"Found {len(sites)} sites")

    # order sites
    sites = sorted(sites, key=lambda site: site.location_uuid)

    pv_sites = []
    for site in sites:
        pv_sites.append(site_to_pydantic(site))

    return PVSites(site_list=pv_sites)


# post_pv_actual: sends data to us, and we save to database
@app.post("/sites/{site_uuid}/pv_actual", tags=["Generation"])
async def post_pv_actual(
    request: Request,
    site_uuid: str,
    pv_actual: MultiplePVActual,
    session: Session = Depends(get_session),
    auth: auth = Depends(auth),
    dp_client: DataPlatformClient = Depends(get_dataplatform_client),
):
    """
    ### This route is used to input actual PV generation.

    Users will upload actual PV generation
    readings in kilowatts (kW) at intervals throughout a given day.
    For example: the average power in kW every 5,10,15 or 30 minutes.

    The actual_generation_kw values should be non-negative floating point numbers
    (e.g., 0.0, 1.5, 10.753, etc).

    #### Parameters
    - **site_uuid**: The unique identifier for the site.
    - **pv_actual_values**: The actual PV generation values for the site.
        You can add one at a time or many. For example:
        {
            "site_uuid": "e6dc5077-0a8e-44b7-aa91-ef6084d66b81",
            "pv_actual_values": [
                {
                    "datetime_utc": "2024-02-09T17:19:35.986Z",
                    "actual_generation_kw": 1.452
                }
            ]
        }

    All datetimes are in UTC.

    **Note**: Users should wait up to 7 days to start experiencing the full
    effects from using live PV data.
    """

    # limit payload size to 1 MB, raise 413 if exceeded
    content_length = int(request.headers.get("Content-Length", 0))
    max_payload_size = 1024 * 1024

    if content_length > max_payload_size:
        raise HTTPException(status_code=413, detail="Payload too large")

    if is_fake():
        print(f"Got {pv_actual.model_dump()} for site {site_uuid}")
        print("Not doing anything with it (yet!)")
        return

    # make sure user has access to this site
    check_user_has_access_to_site(session=session, auth=auth, site_uuid=site_uuid)

    generations = []
    for pv_actual_value in pv_actual.pv_actual_values:
        generations.append(
            {
                "start_utc": pv_actual_value.datetime_utc,
                "power_kw": pv_actual_value.actual_generation_kw,
                "site_uuid": site_uuid,
            }
        )

    # Set the error generation capacity factor from environment variable
    capacity_factor = float(os.getenv("ERROR_GENERATION_CAPACITY_FACTOR", 1.1))

    generation_values_df = pd.DataFrame(generations)
    site = get_site_by_uuid(session=session, site_uuid=site_uuid)
    site_capacity_kw = site.capacity_kw
    exceeded_capacity = generation_values_df[
        generation_values_df["power_kw"] > site_capacity_kw * capacity_factor
    ]
    if len(exceeded_capacity) > 0:
        # alert Sentry and return 422 validation error
        sentry_sdk.capture_message(
            f"Error processing generation values. "
            f"One (or more) values are larger than {capacity_factor} "
            f"times the site capacity of {site_capacity_kw} kWp. "
            f"User: {auth['https://openclimatefix.org/email']}"
            f"Site: {site_uuid}"
        )
        raise HTTPException(
            status_code=422,
            detail=(
                f"Error processing generation values. "
                f"One (or more) values are larger than {capacity_factor} "
                f"times the site capacity of {site_capacity_kw} kWp. "
                "Please adjust this generation value, the site capacity, "
                "or contact support@quartz.solar."
            ),
        )

    logger.debug(f"Adding {len(generation_values_df)} generation values")

    insert_generation_values(session, generation_values_df)
    session.commit()

    dp_uuid = await dp_client.resolve_site_uuid(site.client_location_name)
    if dp_uuid is None:
        logger.error(
            f"Skipping Data Platform stream: no location UUID found for site "
            f"{site_uuid} (client_location_name={site.client_location_name!r})"
        )
    else:
        await dp_client.send_generation_data_to_platform(
            site_uuid=dp_uuid,
            generation_records=generations,
        )


# put_site_info: client can update a site
@app.put("/sites/{site_uuid}", response_model=PVSiteMetadata, tags=["Sites"])
async def put_site_info(
    site_uuid: str,
    site_info: PVSiteEditMetadata,
    session: Session = Depends(get_session),
    auth: dict = Depends(auth),
    dp_client: DataPlatformClient = Depends(get_dataplatform_client),
) -> PVSiteMetadata:
    """
    ### This route allows a user to update site information for a single site.

    #### Parameters
    - **site_uuid**: The site uuid, for example '8d39a579-8bed-490e-800e-1395a8eb6535'
    - **site_info**: The site informations to update.
        You can update one or more fields at a time. For example :
        {"orientation": 170, "tilt": 35, "module_capacity_kw": 5}
    """

    if is_fake():
        print(f"Successfully updated {site_info.model_dump()} for site {site_uuid}")
        print("Not doing anything with it (yet!)")
        site = make_fake_site().site_list[0]
        return site

    site_exists = does_site_exist(session, site_uuid)

    if not site_exists:
        raise HTTPException(status_code=404, detail=f"Site with {site_uuid=} does not exist")

    # make sure user has access to this site
    check_user_has_access_to_site(session=session, auth=auth, site_uuid=site_uuid)

    # capture the current name before it's renamed, so the existing Data Platform
    # location (registered under the current name) can still be resolved
    current_site = get_site_by_uuid(session=session, site_uuid=site_uuid)
    current_client_site_name = current_site.client_location_name

    # update site informations
    site, message = edit_site(session=session, site_uuid=site_uuid, site_info=site_info)

    logger.debug(message)

    await dp_client.update_location(
        site_uuid=site.location_uuid,
        current_client_site_name=current_client_site_name,
        new_client_site_name=site.client_location_name,
        capacity_kw=site.capacity_kw,
        tilt=site.tilt,
        orientation=site.orientation,
    )

    return site_to_pydantic(site)


@app.post("/sites", status_code=201, response_model=PVSiteMetadata, tags=["Sites"])
async def post_site_info(
    site_info: PVSiteInputMetadata,
    session: Session = Depends(get_session),
    auth: dict = Depends(auth),
    dp_client: DataPlatformClient = Depends(get_dataplatform_client),
) -> PVSiteMetadata:
    """
    ### This route allows a user to add a site.

    For example, a user could add a new site by sending a POST request with the following JSON body:

    {"client_site_id": 1 "client_site_name": "Norfolk Solar Farm", "orientation": 180, "tilt": 35,
    "latitude": 52.5, "longitude": 1.5, "inverter_capacity_kw": 5, "module_capacity_kw": 5}

    """

    if is_fake():
        print(f"Successfully added {site_info.model_dump()} for site {site_info.client_site_name}")
        site = make_fake_site().site_list[0]
        return site

    user = get_user_by_email(session=session, email=auth["https://openclimatefix.org/email"])

    site, message = create_site(
        session=session,
        client_site_id=site_info.client_site_id,
        client_site_name=site_info.client_site_name,
        orientation=site_info.orientation,
        tilt=site_info.tilt,
        latitude=site_info.latitude,
        longitude=site_info.longitude,
        inverter_capacity_kw=site_info.inverter_capacity_kw,
        module_capacity_kw=site_info.module_capacity_kw,
        capacity_kw=site_info.module_capacity_kw,
    )

    logger.debug(message)

    # add site
    session.add(site)
    session.commit()

    # make sure the user is added to the site
    user.location_group.locations.append(site)
    session.commit()

    await dp_client.create_location(
        site_uuid=site.location_uuid,
        client_site_name=site.client_location_name,
        latitude=site.latitude,
        longitude=site.longitude,
        capacity_kw=site.capacity_kw,
        tilt=site.tilt,
        orientation=site.orientation,
    )

    return site_to_pydantic(site)


@app.delete("/sites/delete/{site_uuid}", tags=["Sites"])
def delete_site(
    site_uuid: str,
    session: Session = Depends(get_session),
    auth: dict = Depends(auth),
):
    """
    ### This route allows a user to delte a site.

    """

    if is_fake():
        print(f"Got {fake_site_uuid} to delete it.")
        return {"message": "Site deleted successfully"}

    # check user has access to site
    check_user_has_access_to_site(session=session, auth=auth, site_uuid=site_uuid)

    user = get_user_by_email(session=session, email=auth["https://openclimatefix.org/email"])
    logger.info(f"Remove site {site_uuid} for user {user.email} ")

    # remove site from user group,
    remove_site_from_site_group(
        session=session,
        site_uuid=site_uuid,
        site_group_name=user.location_group.location_group_name,
    )

    site = get_site_by_uuid(session=session, site_uuid=site_uuid)
    logger.info(f" Site {site_uuid} is in {len(site.location_groups)} site groups")

    # set to inactive, if not left in any group
    set_site_to_inactive_if_not_in_site_group(
        session=session, site_uuid=site_uuid, user_uuid=user.user_uuid
    )


# get_pv_actual: the client can read pv data from the past
@app.get("/sites/{site_uuid}/pv_actual", response_model=MultiplePVActual, tags=["Generation"])
@cache_response
def get_pv_actual(
    request: Request,
    site_uuid: str,
    session: Session = Depends(get_session),
    auth: dict = Depends(auth),
):
    """### This route returns PV readings from a single PV site.

    All datetimes are in UTC.

    #### Parameters
    - **site_uuid**: The site uuid, for example '8d39a579-8bed-490e-800e-1395a8eb6535'

    """
    if is_fake():
        return make_fake_pv_generation(fake_site_uuid)

    site_exists = does_site_exist(session, site_uuid)

    if not site_exists:
        raise HTTPException(status_code=404)

    check_user_has_access_to_site(session=session, auth=auth, site_uuid=site_uuid)

    actuals = get_pv_actual_many_sites(
        site_uuids=site_uuid, session=session, auth=auth, request=request
    )

    if len(actuals) == 0:
        return Response(status_code=204)

    return actuals[0]


@app.get(
    "/sites/pv_actual",
    response_model=Union[list[MultiplePVActual], list[GenerationSum], MultipleSitePVActualCompact],
    tags=["Generation"],
)
@cache_response
def get_pv_actual_many_sites(
    request: Request,
    site_uuids: str,
    session: Session = Depends(get_session),
    sum_by: Optional[str] = None,
    auth: dict = Depends(auth),
    compact: bool = False,
    start_utc: Optional[str] = None,
    end_utc: Optional[str] = None,
):
    """
    ### Get the actual power generation for a list of sites.

    This route is where you can pull many actual power generations from a list of sites.

     All datetimes are in UTC.

    #### Parameters
    - **site_uuids**: a comma-separated list of 'site_uuids' for example
        '8d39a579-8bed-490e-800e-1395a8eb6535,e6dc5077-0a8e-44b7-aa91-ef6084d66b81'
    - **sum_by**: This can be None, 'total', 'dno' or 'gsp'. The default is None.
        For example if 'dno' the response will be grouped into different DNO groups.
    - **compact**: if True, the response will compact the data.
        This can be useful when pulling data for a large number of sites.
        If True the response object is _ManyForecastCompact_
    """

    if (site_uuids == "[]") or (site_uuids == ""):
        return []

    site_uuids = site_uuids.replace(" ", "")
    site_uuids_list = site_uuids.split(",")

    if start_utc is not None:
        start_utc = datetime.fromisoformat(start_utc)
    if end_utc is not None:
        end_utc = datetime.fromisoformat(end_utc)

    if is_fake():
        return [make_fake_pv_generation(site_uuid) for site_uuid in site_uuids_list]

    # check that uuids are given
    try:
        [uuid.UUID(site_uuid) for site_uuid in site_uuids_list]
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid site_uuids list.")

    check_user_has_access_to_sites(session=session, auth=auth, site_uuids=site_uuids_list)

    if start_utc is None:
        start_utc = get_yesterday_midnight()

    return get_generation_by_sites(
        session,
        site_uuids=site_uuids_list,
        start_utc=start_utc,
        compact=compact,
        sum_by=sum_by,
        end_utc=end_utc,
    )


# get_forecast: Client gets the forecast for their site
@app.get("/sites/{site_uuid}/pv_forecast", response_model=Forecast, tags=["Forecast"])
def get_pv_forecast(
    request: Request,
    site_uuid: str,
    session: Session = Depends(get_session),
    auth: dict = Depends(auth),
    start_utc: Optional[str] = None,
    end_utc: Optional[str] = None,
):
    """
    ### This route is where you can pull a forecast for a single site.

    The user receives a forecast for their PV site.
    The forecast is attached to the **site_uuid** and
    provides a list of forecast values with a
    **target_date_time_utc** and **expected_generation_kw**
    reading every 15 minutes, approximately for 48-hours into the future.

    All datetimes are in UTC, and they represent the start of the 15-minute period.
    The **expected_generation_kw** is the average expected generation over the 15-minute period.

    #### Parameters
    - **site_uuid**: The site uuid, for example '8d39a579-8bed-490e-800e-1395a8eb6535'
    - **start_utc**: Optional start datetime filter (ISO format), defaults to yesterday midnight
    - **end_utc**: Optional end datetime filter (ISO format)
    """
    if is_fake():
        return make_fake_forecast(fake_site_uuid)

    site_exists = does_site_exist(session, site_uuid)

    if not site_exists:
        raise HTTPException(status_code=404)

    check_user_has_access_to_site(session=session, auth=auth, site_uuid=site_uuid)

    forecasts = get_pv_forecast_many_sites(
        site_uuids=site_uuid,
        session=session,
        auth=auth,
        request=request,
        start_utc=start_utc,
        end_utc=end_utc,
    )

    if len(forecasts) == 0:
        return Response(status_code=204)

    return forecasts[0]


@app.get(
    "/sites/pv_forecast",
    tags=["Forecast"],
)
@cache_response
def get_pv_forecast_many_sites(
    request: Request,
    site_uuids: str,
    session: Session = Depends(get_session),
    auth: dict = Depends(auth),
    sum_by: Optional[str] = None,
    start_utc: Optional[str] = None,
    end_utc: Optional[str] = None,
    horizon_minutes: Optional[int] = 0,
    compact: bool = False,
):
    """
    ### Get the forecasts for many sites.

    This route is where you can pull many forecasts from a list of sites.

    All datetimes are in UTC, and they represent the start of the 15-minute period.
    The **expected_generation_kw** is the average expected generation over the 15-minute period.

    #### Parameters
    - **site_uuids**: a comma-separated list of 'site_uuids' for example
        '8d39a579-8bed-490e-800e-1395a8eb6535,e6dc5077-0a8e-44b7-aa91-ef6084d66b81'
    - **sum_by**: This can be None, 'total', 'dno' or 'gsp'. The default is None.
        For example if 'dno' the response will be grouped into different DNO groups.
    - **compact**: if True, the response will compact the data.
        This can be useful when pulling data for a large number of sites.
        If True the response object is _ManyForecastCompact_
    - **horizon_minutes**: if > 0, only forecasts with horizon_minutes <= horizon will be returned.
        The default is 0, which returns the latest forecast values.
    """

    logger.info(f"Getting forecasts for {site_uuids}")

    if is_fake():
        return [make_fake_forecast(fake_site_uuid)]

    if start_utc is not None:
        start_utc = datetime.fromisoformat(start_utc)
    if end_utc is not None:
        end_utc = datetime.fromisoformat(end_utc)
        if end_utc.tzinfo is None:
            end_utc = end_utc.replace(tzinfo=timezone.utc)

    if start_utc is None:
        start_utc = get_yesterday_midnight()

    if (site_uuids == "[]") or (site_uuids == ""):
        return []

    site_uuids = site_uuids.replace(" ", "")

    site_uuids_list = site_uuids.split(",")

    # check that uuids are given
    try:
        [uuid.UUID(site_uuid) for site_uuid in site_uuids_list]
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid site_uuids list.")

    check_user_has_access_to_sites(session=session, auth=auth, site_uuids=site_uuids_list)

    logger.debug(f"Loading forecast from {start_utc}")

    forecasts = get_forecasts_by_sites(
        session,
        site_uuids=site_uuids_list,
        start_utc=start_utc,
        end_utc=end_utc,
        horizon_minutes=horizon_minutes,
        compact=compact,
        sum_by=sum_by,
    )

    return forecasts


@app.get("/sites/{site_uuid}/clearsky_estimate", response_model=ClearskyEstimate, tags=["Forecast"])
@cache_response
def get_pv_estimate_clearsky(
    request: Request,
    site_uuid: str,
    session: Session = Depends(get_session),
    auth: dict = Depends(auth),
):
    """
    ### Gets a estimate of power production under a clear sky

    #### Parameters
    - **site_uuid**: The site uuid, for example '8d39a579-8bed-490e-800e-1395a8eb6535'

    """
    if not is_fake():
        site_exists = does_site_exist(session, site_uuid)
        if not site_exists:
            raise HTTPException(status_code=404)

    clearsky_estimates = get_pv_estimate_clearsky_many_sites(site_uuid, session)
    return clearsky_estimates[0]


@app.get("/sites/clearsky_estimate", response_model=list[ClearskyEstimate], tags=["Forecast"])
def get_pv_estimate_clearsky_many_sites(
    site_uuids: str,
    session: Session = Depends(get_session),
):
    """
    ### Gets a estimate of power production under a clear sky for multiple sites.

    #### Parameters
    - **site_uuids**: a comma-separated list of 'site_uuids' for example
        '8d39a579-8bed-490e-800e-1395a8eb6535,e6dc5077-0a8e-44b7-aa91-ef6084d66b81'

    """

    if is_fake():
        sites = make_fake_site().site_list
    else:
        site_uuids_list = site_uuids.split(",")
        sites = get_sites_by_uuids(session, site_uuids_list)

    res = []

    for site in sites:
        loc = location.Location(site.latitude, site.longitude)

        # Create DatetimeIndex over four days, with a frequency of 15 minutes.
        # Starts from midnight yesterday.
        times = pd.date_range(start=get_yesterday_midnight(), periods=384, freq="15min", tz="UTC")
        clearsky = loc.get_clearsky(times)
        solar_position = loc.get_solarposition(times=times)

        # Using default tilt of 0 and orientation of 180 from defaults of PVSystem
        tilt = site.tilt or 0
        orientation = site.orientation or 180

        # Using default DC overloading factor of 1.3
        module_capacity = site.module_capacity_kw or site.inverter_capacity_kw * 1.3

        irr = irradiance.get_total_irradiance(
            surface_tilt=tilt,
            surface_azimuth=orientation,
            dni=clearsky["dni"],
            ghi=clearsky["ghi"],
            dhi=clearsky["dhi"],
            solar_zenith=solar_position["apparent_zenith"],
            solar_azimuth=solar_position["azimuth"],
        )

        # Value for "gamma_pdc" is set to the fixed temp. coeff. used in PVWatts V1
        # @TODO: allow differing inverter and module capacities
        # addressed in https://github.com/openclimatefix/pv-site-api/issues/54
        pv_system = pvsystem.PVSystem(
            surface_tilt=tilt,
            surface_azimuth=orientation,
            module_parameters={"pdc0": module_capacity, "gamma_pdc": -0.005},
            inverter_parameters={"pdc0": site.inverter_capacity_kw},
        )
        pac = irr.apply(
            lambda row: pv_system.get_ac("pvwatts", pv_system.pvwatts_dc(row["poa_global"], 25)),
            axis=1,
        )
        pac = pac.reset_index()
        pac = pac.rename(columns={"index": "target_datetime_utc", 0: "clearsky_generation_kw"})
        pac["target_datetime_utc"] = pac["target_datetime_utc"].dt.tz_convert(None)
        res.append({"clearsky_estimate": pac.to_dict("records")})

    return res


# get_status: get the status of the system
@app.get("/api_status", response_model=PVSiteAPIStatus, tags=["API Information"])
def get_status(session: Session = Depends(get_session)):
    """This route gets the status of the system.

    It's mostly used by OCF to
    make sure things are running smoothly.
    """

    if is_fake():
        return make_fake_status()

    status = get_latest_status(session=session)

    status = PVSiteAPIStatus(status=status.status, message=status.message)

    return status


@app.get("/", tags=["API Information"], include_in_schema=False)
def get_api_information():
    """
    ####  This route returns basic information about the Quartz PV Site API.

    """

    logger.info("Route / has been called")

    return {
        "title": "Quartz PV Site API",
        "version": pv_site_api.__version__,
        "progress": "The Quartz PV Site API is still under construction.",
    }


@app.get("/favicon.ico", include_in_schema=False)
def get_favicon() -> FileResponse:
    """Get favicon"""
    return FileResponse(f"{folder}/favicon.ico")


@app.get("/QUARTZSOLAR_LOGO_SECONDARY_BLACK_1.png", include_in_schema=False)
def get_nowcasting_logo() -> FileResponse:
    """Get logo"""
    return FileResponse(f"{folder}/QUARTZSOLAR_LOGO_SECONDARY_BLACK_1.png")


@app.get("/docs", include_in_schema=False)
def redoc_html():
    """### Render ReDoc with custom theme options included"""
    return get_redoc_html_with_theme(
        title=title,
    )


# OpenAPI (ReDoc) custom theme
def custom_openapi():
    """Make custom redoc theme"""
    if app.openapi_schema:
        return app.openapi_schema
    openapi_schema = get_openapi(
        title=title,
        version=pv_site_api.__version__,
        description=description,
        contact={
            "name": "Quartz Solar by Open Climate Fix",
            "url": "https://quartz.solar",
            "email": "support@quartz.solar",
        },
        license_info={
            "name": "MIT License",
            "url": "https://github.com/openclimatefix/nowcasting_api/blob/main/LICENSE",
        },
        routes=app.routes,
    )
    openapi_schema["info"]["x-logo"] = {"url": "/QUARTZSOLAR_LOGO_SECONDARY_BLACK_1.png"}
    app.openapi_schema = openapi_schema
    return app.openapi_schema


app.openapi = custom_openapi
