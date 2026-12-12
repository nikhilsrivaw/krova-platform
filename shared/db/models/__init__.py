"""Every model, imported here so Alembic and SQLAlchemy see the full metadata."""

from shared.db.base import Base
from shared.db.models.billing import AiShadowRun, UsageEvent, UsageEventType
from shared.db.models.push_subscription import PushSubscription
from shared.db.models.activity import ActivityLog
from shared.db.models.invoice import Invoice, InvoiceCounter
from shared.db.models.payments import Payment, Subscription, Wallet, WalletEntry
from shared.db.models.presence import ConversationRead, ThreadPresence
from shared.db.models.routing import FeedbackRequest, RoutingRule, Team, TeamMember, TeamRequest
from shared.db.models.command_audit import CommandAudit
from shared.db.models.canned_response import CannedResponse
from shared.db.models.case import Case, CaseStatus
from shared.db.models.claim import ClaimStatus, InsuranceClaim
from shared.db.models.campaign import (
    Audience,
    Campaign,
    CampaignRecipient,
    CampaignStatus,
    CampaignStep,
    CampaignStepRecipient,
)
from shared.db.models.call_campaign import (
    CallCampaign,
    CallCampaignRecipient,
    CallCampaignRecipientStatus,
    CallCampaignStatus,
    CallScript,
    CallScriptResponse,
    SurveySession,
)
from shared.db.models.crm import CustomerDate, CustomerNote, CustomerTag, TagStatus
from shared.db.models.inbound_lead import InboundLead
from shared.db.models.lead_form import LeadForm
from shared.db.models.zoho import ZohoConnection
from shared.db.models.import_run import ImportRun
from shared.db.models.instagram_carousel import InstagramCarousel
from shared.db.models.channel import (
    Call,
    Channel,
    ChannelConnection,
    ConnectionStatus,
    Direction,
    Message,
    VoiceProvisioning,
    VoiceProvisioningStatus,
    WhatsAppUsage,
)
from shared.db.models.integrations import (
    ApiKey,
    AutomationRuleCustomer,
    AutomationRunLog,
    AutomationStep,
    AutomationStepRun,
    CalendarConnection,
    EmailSendConnection,
    GitHubConnection,
    OutboundWebhook,
    PostCallActionRule,
    StripeConnection,
    WebhookEventType,
)
from shared.db.models.identity import (
    Business,
    BusinessMember,
    BusinessRole,
    Customer,
    CustomerIdentity,
    CustomerLifecycleEvent,
    IdentityKind,
    RefreshToken,
    User,
)
from shared.db.models.intelligence import (
    BusinessDNA,
    Commitment,
    CommitmentDirection,
    CommitmentKind,
    CommitmentStatus,
    CustomerIntelligence,
    Escalation,
    Insight,
    InstallmentPlan,
)
from shared.db.models.draft import DraftAction, DraftStatus, MessageDraft
from shared.db.models.flow import FlowSendLog, FlowStatus, WhatsAppFlow
from shared.db.models.job import Job, JobStatus
from shared.db.models.knowledge import KnowledgeItem, KnowledgeKind, KnowledgeSource, KnowledgeVector, ReplyCacheEntry
from shared.db.models.number_request import NumberRequest, NumberRequestStatus, NumberRequestType
from shared.db.models.support import SupportTicket, SupportTicketCategory, SupportTicketStatus
from shared.db.models.order import AbandonedCheckout, Order, OrderStatus, ShippingConnection, StoreConnection
from shared.db.models.otp import OtpCode
from shared.db.models.product import Product, ProductVariant
from shared.db.models.payment_link import PaymentGatewayConnection, PaymentLink
from shared.db.models.quotation import OPEN_STATUSES, Quotation, QuotationItem, QuotationStatus
from shared.db.models.property import ListingType, Property, PropertyStatus
from shared.db.models.queue import QueueEntry, QueueStatus
from shared.db.models.shift import Shift, ShiftSession
from shared.db.models.scheduling import (
    Appointment,
    AppointmentStatus,
    AvailabilityException,
    AvailabilityRule,
    Department,
    Doctor,
    IntakeChannel,
)
from shared.db.models.template import (
    MessageTemplate,
    TemplateCategory,
    TemplateStatus,
)
from shared.db.models.web_widget import WebSession, WebWidgetConfig

__all__ = [
    "SurveySession",
    "Base",
    "AbandonedCheckout",
    "ApiKey",
    "Appointment",
    "AutomationRuleCustomer",
    "AutomationRunLog",
    "AutomationStep",
    "AutomationStepRun",
    "AppointmentStatus",
    "Audience",
    "AvailabilityException",
    "AvailabilityRule",
    "Business",
    "Case",
    "CaseStatus",
    "BusinessDNA",
    "BusinessMember",
    "BusinessRole",
    "Call",
    "CalendarConnection",
    "CallCampaign",
    "CallCampaignRecipient",
    "CallCampaignRecipientStatus",
    "CallCampaignStatus",
    "Campaign",
    "CampaignRecipient",
    "CampaignStatus",
    "CampaignStep",
    "CampaignStepRecipient",
    "CannedResponse",
    "Channel",
    "ChannelConnection",
    "WhatsAppUsage",
    "ClaimStatus",
    "Commitment",
    "CommitmentDirection",
    "CommitmentKind",
    "CommitmentStatus",
    "ConnectionStatus",
    "DraftAction",
    "DraftStatus",
    "Customer",
    "CustomerIdentity",
    "CustomerIntelligence",
    "CustomerLifecycleEvent",
    "CustomerDate",
    "CustomerNote",
    "CustomerTag",
    "TagStatus",
    "InboundLead",
    "LeadForm",
    "ZohoConnection",
    "ImportRun",
    "Department",
    "Direction",
    "Doctor",
    "EmailSendConnection",
    "Escalation",
    "GitHubConnection",
    "FlowSendLog",
    "FlowStatus",
    "IdentityKind",
    "InsuranceClaim",
    "IntakeChannel",
    "Insight",
    "InstallmentPlan",
    "InstagramCarousel",
    "Job",
    "KnowledgeItem",
    "KnowledgeKind",
    "KnowledgeSource",
    "KnowledgeVector",
    "ReplyCacheEntry",
    "JobStatus",
    "ListingType",
    "Message",
    "NumberRequest",
    "NumberRequestStatus",
    "NumberRequestType",
    "SupportTicket",
    "SupportTicketCategory",
    "SupportTicketStatus",
    "MessageDraft",
    "MessageTemplate",
    "Order",
    "OtpCode",
    "OrderStatus",
    "Product",
    "ProductVariant",
    "Quotation",
    "QuotationItem",
    "QuotationStatus",
    "OPEN_STATUSES",
    "OutboundWebhook",
    "Property",
    "PropertyStatus",
    "QueueEntry",
    "QueueStatus",
    "RefreshToken",
    "Shift",
    "ShiftSession",
    "ShippingConnection",
    "StoreConnection",
    "StripeConnection",
    "PaymentGatewayConnection",
    "PaymentLink",
    "TemplateCategory",
    "TemplateStatus",
    "UsageEvent",
    "UsageEventType",
    "AiShadowRun",
    "PushSubscription",
    "ActivityLog",
    "Invoice",
    "InvoiceCounter",
    "Payment",
    "Subscription",
    "Wallet",
    "WalletEntry",
    "ThreadPresence",
    "ConversationRead",
    "RoutingRule",
    "Team",
    "TeamRequest",
    "FeedbackRequest",
    "TeamMember",
    "CommandAudit",
    "User",
    "VoiceProvisioning",
    "VoiceProvisioningStatus",
    "WebSession",
    "WebWidgetConfig",
    "WebhookEventType",
    "WhatsAppFlow",
]
