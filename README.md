# SmartBiz

<<<<<<< HEAD
SmartBiz is a retail business management platform built to help shop owners
and retail teams manage day-to-day operations from one place. It combines a
point-of-sale experience with inventory control, customer and credit tracking,
supplier purchasing, cash management, reporting, notifications, realtime
updates, and retail AI assistance.

The platform is designed for businesses that need a clear operational picture:
what was sold, what stock is available, who owes the business, what has been
spent, what must be restocked, and how performance is changing.

## Why SmartBiz

- **Reduce manual work:** record sales, payments, expenses, purchases, and
  stock movements in connected workflows.
- **Protect stock accuracy:** update inventory from purchases, sales, returns,
  transfers, adjustments, waste, and physical counts.
- **Improve cash visibility:** monitor sales, payments, payouts, opening
  balances, closing balances, and cash variances.
- **Manage customer credit:** track customer balances and due amounts so
  outstanding payments are easier to follow up.
- **Prevent stockouts:** surface low-stock alerts and support purchase-order
  planning from a supplier and product workflow.
- **Make better decisions:** use dashboards and reports to understand revenue,
  expenses, margins, stock value, and retail trends.
- **Keep teams informed:** deliver notifications and realtime retail events
  across the active working session.
- **Use AI as decision support:** generate retail insights, forecasts,
  recommendations, explanations, and an assistant experience from business data.

## Core Features

### Point of Sale and Sales

- Fast retail checkout for cash, M-Pesa, card, bank transfer, credit, and other
  payment methods
- Product barcode lookup
- Sales totals, discounts, tax, shipping, tips, and partial payments
- Sale items, returns, payments, receipts, delivery details, and order statuses
- Offline retail sale capture with idempotent synchronization
- M-Pesa Daraja integration, including STK Push, C2B callbacks, transaction
  matching, and manual receipt verification

### Inventory

- Product and category management
- SKU and barcode support
- Stock quantities and configurable low-stock levels
- Purchases, sales, returns, adjustments, transfers, waste, and stock counts
- Supplier receipts and inventory movement history
- Inventory alerts for low stock and other stock conditions

### Customers and Credit

- Customer profiles and contact information
- Customer credit limits and account balances
- Credit sales and due-date tracking
- Customer purchase and payment history
- M-Pesa credit activity and unmatched transaction matching

### Expenses

- Expense capture and categorization
- Recurring expenses
- Expense reports and operational cost visibility

### Suppliers and Purchase Orders

- Supplier records with contact details and lead times
- Retail purchase-order creation and status tracking
- Ordered, received, and remaining quantities
- Purchase totals and supplier notes
- Inventory updates when purchase quantities are received

### Cash Drawers

- Open and close retail cash drawer sessions
- Record opening and counted balances
- Track cash payouts, including supplier payments, staff advances, transport,
  and miscellaneous expenses
- Calculate expected balances and cash variances

### Branches and Accounts

- Separate business and branch context
- Main and additional retail branch management
- Staff access through role-aware account handling
- Business settings and capability configuration

### Reports and Analytics

- Sales and revenue summaries
- Expense and payment information
- Inventory and stock-value views
- Customer and credit reporting
- Retail dashboards with actionable operational metrics

### Notifications and Realtime Updates

- Dashboard notifications
- Business event notifications
- Django Channels and WebSocket support
- In-memory channel support for local development
- Redis-backed channel support for deployed environments

### AI Insights and Assistance

- Retail sales, inventory, expense, customer, and product insights
- Rule-based, statistical, and machine-learning insight sources
- Demand forecasts and forecast results
- Insight explanations, severity, confidence, and feedback
- AI recommendation and delivery workflows
- SmartBiz assistant integration
- Separate local AI engine workspace for experimentation and model training

## Technology

- Python and Django
- Django REST Framework
- Django Channels and Daphne
- SQLite for local development
- PostgreSQL when `DATABASE_URL` or `POSTGRES_URL` is configured
- Redis for production-style realtime channel delivery
- scikit-learn, pandas, NumPy, and joblib for analytics and AI
- Bootstrap-style server-rendered templates and JavaScript
- M-Pesa Daraja APIs

## Getting Started

### Requirements

- Python 3.12 or newer
- pip and virtual environments
- Redis only when using the Redis channel layer


## AI Development Workspace

The `smartbiz_ai_engine/` directory is a separate workspace for local
experimentation and model development. It contains local datasets, scripts,
training artifacts, and pipeline code for retail-only intelligence.

See [smartbiz_ai_engine/README.md](smartbiz_ai_engine/README.md) for its setup
and local workflow.

The main platform also exposes AI management commands:

```powershell
python manage.py seed_local_training_data --business-name "Local AI Lab" --days 30 --products 3
python manage.py train_local_model --business-name "Local AI Lab" --horizon 7 --seed-if-missing
python manage.py run_intelligence
```


## Retail-Only Scope

SmartBiz is currently retail-only. The active codebase is not intended to
contain hospitality, salon, automotive, or other removed vertical-specific
implementations.

Historical vertical code is preserved outside the active platform:

- Git tag: `pre-retail-only`
- Archive branch: `archive/multi-vertical`
=======
SmartBiz is currently a retail-only business management platform.

Removed vertical-specific code is preserved only in Git:

- Tag: `pre-retail-only`
- Archive branch: `archive/multi-vertical`

The active platform includes retail sales/POS, inventory, customers and credit,
expenses, suppliers and purchase orders, cash drawers, reports, notifications,
realtime retail events, and retail AI insights and assistance.
>>>>>>> f5a1b17242cb63f0b7fdc837146ea5372403baf3
