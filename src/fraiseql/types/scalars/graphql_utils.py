"""GraphQL scalar mapping utilities for FraiseQL.

This module defines a mapping between common Python types (e.g., `uuid.UUID`,
`datetime.datetime`) and their corresponding GraphQL scalar types. It supports both
standard GraphQL scalars (e.g., `GraphQLString`, `GraphQLInt`, `GraphQLID`) and custom
FraiseQL scalars with serialization logic.

The core function `convert_scalar_to_graphql()` is used to translate a Python type
annotation into its GraphQL scalar equivalent during schema generation.

Raises:
    TypeError: If the provided Python type has no corresponding GraphQL scalar.
"""

import datetime as dt
import decimal
import ipaddress
import uuid

from graphql import (
    GraphQLBoolean,
    GraphQLFloat,
    GraphQLID,
    GraphQLInt,
    GraphQLScalarType,
    GraphQLString,
)

from .airport_code import AirportCodeField, AirportCodeScalar
from .api_key import ApiKeyField, ApiKeyScalar
from .cidr import CIDRField, CIDRScalar
from .color import ColorField, ColorScalar
from .container_number import ContainerNumberField, ContainerNumberScalar
from .coordinates import CoordinateField, CoordinateScalar
from .currency_code import CurrencyCodeField, CurrencyCodeScalar
from .cusip import CUSIPField, CUSIPScalar
from .date import DateField, DateScalar
from .daterange import DateRangeField, DateRangeScalar
from .datetime import DateTimeField, DateTimeScalar
from .decimal import DecimalScalar
from .domain_name import DomainNameField, DomainNameScalar
from .duration import DurationField, DurationScalar
from .email_address import EmailAddressField, EmailAddressScalar
from .exchange_code import ExchangeCodeField, ExchangeCodeScalar
from .exchange_rate import ExchangeRateField, ExchangeRateScalar
from .file import FileField, FileScalar
from .flight_number import FlightNumberField, FlightNumberScalar
from .hash_sha256 import HashSHA256Field, HashSHA256Scalar
from .hostname import HostnameField, HostnameScalar
from .html import HTMLField, HTMLScalar
from .iban import IBANField, IBANScalar
from .id_scalar import ID
from .image import ImageField, ImageScalar
from .ip_address import IpAddressField, IpAddressScalar, SubnetMaskScalar
from .isin import ISINField, ISINScalar
from .json import JSONField, JSONScalar
from .language_code import LanguageCodeField, LanguageCodeScalar
from .latitude import LatitudeField, LatitudeScalar
from .lei import LEIField, LEIScalar
from .license_plate import LicensePlateField, LicensePlateScalar
from .locale_code import LocaleCodeField, LocaleCodeScalar
from .longitude import LongitudeField, LongitudeScalar
from .ltree import LTreeField, LTreeScalar
from .mac_address import MacAddressField, MacAddressScalar
from .markdown import MarkdownField, MarkdownScalar
from .mic import MICField, MICScalar
from .mime_type import MimeTypeField, MimeTypeScalar
from .money import MoneyField, MoneyScalar
from .percentage import PercentageField, PercentageScalar
from .phone_number import PhoneNumberField, PhoneNumberScalar
from .port import PortField, PortScalar
from .port_code import PortCodeField, PortCodeScalar
from .postal_code import PostalCodeField, PostalCodeScalar
from .sedol import SEDOLField, SEDOLScalar
from .semantic_version import SemanticVersionField, SemanticVersionScalar
from .slug import SlugField, SlugScalar
from .stock_symbol import StockSymbolField, StockSymbolScalar
from .time import TimeField, TimeScalar
from .timezone import TimezoneField, TimezoneScalar
from .tracking_number import TrackingNumberField, TrackingNumberScalar
from .url import URLField, URLScalar
from .uuid import UUIDField, UUIDScalar
from .vin import VINField, VINScalar


def convert_scalar_to_graphql(typ: type) -> GraphQLScalarType:
    """Convert a Python type to a corresponding GraphQL scalar type.

    Type mapping:
    - ID (NewType): Maps to GraphQL's built-in ID scalar
    - uuid.UUID: Maps to UUIDScalar (name="UUID") for semantic correctness

    Note: UUID validation for ID fields is handled at the input validation layer,
    controlled by SchemaConfig.id_policy. The scalar itself uses GraphQL's built-in
    ID to avoid "Redefinition of reserved type 'ID'" errors from graphql-core.
    """
    scalar_map: dict[type, GraphQLScalarType] = {
        str: GraphQLString,
        int: GraphQLInt,
        float: GraphQLFloat,
        bool: GraphQLBoolean,
        JSONField: JSONScalar,
        dict: JSONScalar,
        # uuid.UUID always maps to UUIDScalar (semantic correctness)
        # UUID is a specific format, not necessarily an identifier
        uuid.UUID: UUIDScalar,  # uuid.UUID → "UUID" scalar
        UUIDField: UUIDScalar,  # Explicit UUID field → "UUID" scalar
        # ID type annotation uses GraphQL's built-in ID scalar
        ID: GraphQLID,  # ID → GraphQL's built-in "ID" scalar
        dt.date: DateScalar,
        dt.datetime: DateTimeScalar,
        dt.time: GraphQLString,
        decimal.Decimal: DecimalScalar,
        ipaddress.IPv4Address: IpAddressScalar,
        ipaddress.IPv4Network: SubnetMaskScalar,
        IpAddressField: IpAddressScalar,
        CoordinateField: CoordinateScalar,
        EmailAddressField: EmailAddressScalar,
        CIDRField: CIDRScalar,
        DateRangeField: DateRangeScalar,
        HostnameField: HostnameScalar,
        LTreeField: LTreeScalar,
        MacAddressField: MacAddressScalar,
        PortField: PortScalar,
        # Every marker exported from fraiseql.types maps to its own scalar
        AirportCodeField: AirportCodeScalar,
        ApiKeyField: ApiKeyScalar,
        CUSIPField: CUSIPScalar,
        ColorField: ColorScalar,
        ContainerNumberField: ContainerNumberScalar,
        CurrencyCodeField: CurrencyCodeScalar,
        DateField: DateScalar,
        DateTimeField: DateTimeScalar,
        DomainNameField: DomainNameScalar,
        DurationField: DurationScalar,
        ExchangeCodeField: ExchangeCodeScalar,
        ExchangeRateField: ExchangeRateScalar,
        FileField: FileScalar,
        FlightNumberField: FlightNumberScalar,
        HTMLField: HTMLScalar,
        HashSHA256Field: HashSHA256Scalar,
        IBANField: IBANScalar,
        ISINField: ISINScalar,
        ImageField: ImageScalar,
        LEIField: LEIScalar,
        LanguageCodeField: LanguageCodeScalar,
        LatitudeField: LatitudeScalar,
        LicensePlateField: LicensePlateScalar,
        LocaleCodeField: LocaleCodeScalar,
        LongitudeField: LongitudeScalar,
        MICField: MICScalar,
        MarkdownField: MarkdownScalar,
        MimeTypeField: MimeTypeScalar,
        MoneyField: MoneyScalar,
        PercentageField: PercentageScalar,
        PhoneNumberField: PhoneNumberScalar,
        PortCodeField: PortCodeScalar,
        PostalCodeField: PostalCodeScalar,
        SEDOLField: SEDOLScalar,
        SemanticVersionField: SemanticVersionScalar,
        SlugField: SlugScalar,
        StockSymbolField: StockSymbolScalar,
        TimeField: TimeScalar,
        TimezoneField: TimezoneScalar,
        TrackingNumberField: TrackingNumberScalar,
        URLField: URLScalar,
        VINField: VINScalar,
        # Note: tuple and list are too generic to map to specific scalars
    }

    if typ in scalar_map:
        return scalar_map[typ]

    msg = f"Unsupported scalar type: {typ}"
    raise TypeError(msg)
