# Types for Leads & Clients
TYPE_OPTIONS = [
    "None",
    "Retail",
    "Wholesale",
    "Services",
    "Manufacturing",
    "Construction",
    "Real Estate",
    "Healthcare",
    "Technology",
    "Education",
    "Finance & Insurance",
    "Hospitality",
    "Transportation & Logistics",
    "Non-Profit",
    "Government",
]




# Lead-specific statuses
LEAD_STATUS_OPTIONS = ["open", "qualified", "proposal", "won", "lost"]

# Lead sources
LEAD_SOURCE_OPTIONS = [
    "Website",
    "Referral",
    "Cold Call",
    "Email Campaign",
    "Social Media",
    "Trade Show",
    "Advertisement",
    "Partner",
    "Other"
]

# Client statuses 
CLIENT_STATUS_OPTIONS = ["new", "prospect", "active", "inactive"]

# Phone labels
PHONE_LABELS = ["work", "mobile", "home", "fax", "other"]

# Interaction kinds (optional; blank means not recorded)
INTERACTION_TYPE_OPTIONS = ["call", "meeting", "email", "text", "other"]

# Follow-up options (Interaction)
FOLLOW_UP_STATUS_OPTIONS = ["pending", "contacted", "completed", "rescheduled"]

# Project statuses
PROJECT_STATUS_OPTIONS = ["active", "pending", "completed", "cancelled", "lost"]  # matches the web form

# Account statuses
ACCOUNT_STATUS_OPTIONS = ["active", "inactive", "closed"]