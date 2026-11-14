"""Shared data types.

The enums are the single source of truth for label values: the labeling rubric, the
ground-truth CSV and (from Phase 3) the LLM's output schema all use these exact strings,
so accuracy is an exact-match comparison.
"""
from enum import StrEnum

from pydantic import BaseModel


class Industry(StrEnum):
    SALES_MARKETING = "sales_marketing"
    CUSTOMER_SUPPORT = "customer_support"
    DEVELOPER_TOOLS = "developer_tools"
    DATA_AI = "data_ai"
    SECURITY = "security"
    FINTECH = "fintech"
    HR_WORKFORCE = "hr_workforce"
    PRODUCTIVITY_COLLABORATION = "productivity_collaboration"
    HEALTHCARE = "healthcare"
    COMMERCE_MARKETPLACES = "commerce_marketplaces"
    EDUCATION = "education"
    TRANSPORTATION_LOGISTICS = "transportation_logistics"
    MEDIA_SOCIAL = "media_social"
    HARDWARE_DEVICES = "hardware_devices"
    OTHER = "other"


class EmployeeBand(StrEnum):
    B1_10 = "1-10"
    B11_50 = "11-50"
    B51_200 = "51-200"
    B201_1000 = "201-1000"
    B1000_PLUS = "1000+"


class BusinessModel(StrEnum):
    B2B = "B2B"
    B2C = "B2C"
    BOTH = "both"


class Ats(StrEnum):
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    OTHER = "other"
    NONE = "none"


class Tier(StrEnum):
    A = "A"
    B = "B"
    C = "C"
    DQ = "DQ"


class Account(BaseModel):
    domain: str
    company_name: str | None = None
