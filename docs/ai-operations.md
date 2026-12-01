# SmartBiz AI operations

The retail sidebar separates the external conversational assistant from the internal
business-data engine:

- **SmartBiz AI** opens the existing embedded assistant. The app bridge can send it
  selected aggregate dashboard metrics for the signed-in business.
- **AI Insights & Forecasts** shows insights and forecasts generated from SmartBiz
  records. The internal engine currently creates business recommendations; it does
  not automatically change prices, stock, sales, or other operational records.

## Daily refresh

Run this command once per day from the deployed application environment to refresh
insights and the sales forecast for every active business:

```powershell
python manage.py run_intelligence --forecast --draft-purchase-orders
```

The repository does not define a deployment scheduler. Configure the command in
the host's scheduler, using the deployed virtual-environment Python and the
repository as the working directory. For Windows Task Scheduler, set:

- **Program:** `<deployment>\venv\Scripts\python.exe`
- **Arguments:** `manage.py run_intelligence --forecast --draft-purchase-orders`
- **Start in:** `<deployment>`
- **Trigger:** Daily

For a Linux cron host, an equivalent entry is:

```cron
15 2 * * * cd /path/to/smartbiz-Ai && /path/to/venv/bin/python manage.py run_intelligence --forecast --draft-purchase-orders
```

Review the command output and application logs after deployment. Run one manual
refresh first to verify database access and model artifact availability.

## Scope and automation safety

The scheduled job processes business records used by the current insight and
forecast pipeline. Forecasts are estimates, and recommendations are for a person
to review. This is not infrastructure monitoring (for example uptime, errors, or
resource use). Stock adjustments and price changes remain suggestions; the only
write-side automation is the reviewable purchase-order draft described below.

The optional purchase-order draft step is restricted to retail businesses. It
uses the product's configured reorder quantity and purchase cost, and only matches
an active retail supplier by the product's existing supplier name. It skips
products already covered by an open draft, sent, or partially received purchase
order. Drafts are never sent to suppliers automatically; a staff member must
review and send them.
