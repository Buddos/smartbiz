from django import forms
from django.core.validators import MinLengthValidator
from .models import Business, BusinessSettings, BusinessBranch

class BusinessSetupForm(forms.ModelForm):
    """Form for initial business setup."""
    
    class Meta:
        model = Business
        fields = [
            'name', 'business_size',
            'email', 'phone_number', 'address', 'city', 'county',
            'description', 'registration_number', 'tax_id',
            'currency', 'timezone'
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': 'input-field', 'placeholder': 'e.g., Amina\'s Grocery Store'}),
            'business_size': forms.Select(attrs={'class': 'input-field'}),
            'email': forms.EmailInput(attrs={'class': 'input-field', 'placeholder': 'business@email.com'}),
            'phone_number': forms.TextInput(attrs={'class': 'input-field', 'placeholder': '+254 700 000 000'}),
            'address': forms.Textarea(attrs={'class': 'input-field', 'rows': 2, 'placeholder': 'Street address'}),
            'city': forms.TextInput(attrs={'class': 'input-field', 'placeholder': 'Nairobi'}),
            'county': forms.TextInput(attrs={'class': 'input-field', 'placeholder': 'Nairobi County'}),
            'description': forms.Textarea(attrs={'class': 'input-field', 'rows': 3, 'placeholder': 'Brief description of your business'}),
            'registration_number': forms.TextInput(attrs={'class': 'input-field', 'placeholder': 'Business registration number'}),
            'tax_id': forms.TextInput(attrs={'class': 'input-field', 'placeholder': 'KRA PIN (optional)'}),
            'currency': forms.Select(attrs={'class': 'input-field'}),
            'timezone': forms.Select(attrs={'class': 'input-field'}),
        }
    
    def clean_name(self):
        name = self.cleaned_data.get('name')
        if len(name) < 2:
            raise forms.ValidationError('Business name must be at least 2 characters.')
        return name
    
    def clean_phone_number(self):
        phone = self.cleaned_data.get('phone_number')
        if not phone:
            raise forms.ValidationError('Phone number is required.')
        return phone

class BusinessUpdateForm(forms.ModelForm):
    """Form for updating business details."""
    
    class Meta:
        model = Business
        fields = [
            'name', 'business_size',
            'email', 'phone_number', 'address', 'city', 'county',
            'description', 'registration_number', 'tax_id',
            'logo', 'currency', 'timezone'
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': 'input-field'}),
            'business_size': forms.Select(attrs={'class': 'input-field'}),
            'email': forms.EmailInput(attrs={'class': 'input-field'}),
            'phone_number': forms.TextInput(attrs={'class': 'input-field'}),
            'address': forms.Textarea(attrs={'class': 'input-field', 'rows': 2}),
            'city': forms.TextInput(attrs={'class': 'input-field'}),
            'county': forms.TextInput(attrs={'class': 'input-field'}),
            'description': forms.Textarea(attrs={'class': 'input-field', 'rows': 3}),
            'registration_number': forms.TextInput(attrs={'class': 'input-field'}),
            'tax_id': forms.TextInput(attrs={'class': 'input-field'}),
            'logo': forms.FileInput(attrs={'class': 'input-field'}),
            'currency': forms.Select(attrs={'class': 'input-field'}),
            'timezone': forms.Select(attrs={'class': 'input-field'}),
        }


class BusinessProfileSettingsForm(forms.ModelForm):
    class Meta:
        model = Business
        fields = [
            "name", "logo", "phone_number", "address", "city",
            "tax_id", "currency", "fiscal_year_start",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"class": "settings-input"}),
            "logo": forms.FileInput(attrs={"class": "settings-input", "accept": "image/*"}),
            "phone_number": forms.TextInput(attrs={"class": "settings-input"}),
            "address": forms.Textarea(attrs={"class": "settings-input", "rows": 2}),
            "city": forms.TextInput(attrs={"class": "settings-input"}),
            "tax_id": forms.TextInput(attrs={"class": "settings-input", "placeholder": "Optional"}),
            "currency": forms.Select(attrs={"class": "settings-input"}),
            "fiscal_year_start": forms.DateInput(attrs={"class": "settings-input", "type": "date"}),
        }


class SalesReceiptSettingsForm(forms.ModelForm):
    class Meta:
        model = BusinessSettings
        fields = [
            "receipt_header", "receipt_footer", "receipt_show_logo",
            "receipt_paper_size", "show_stock_on_receipt", "invoice_prefix",
            "vat_registered", "tax_rate", "tax_inclusive",
            "discount_approval_limit", "allow_out_of_stock_sales",
        ]
        widgets = {
            "receipt_header": forms.TextInput(attrs={"class": "settings-input"}),
            "receipt_footer": forms.Textarea(attrs={"class": "settings-input", "rows": 2}),
            "receipt_show_logo": forms.CheckboxInput(attrs={"class": "settings-checkbox"}),
            "receipt_paper_size": forms.Select(attrs={"class": "settings-input"}),
            "show_stock_on_receipt": forms.CheckboxInput(attrs={"class": "settings-checkbox"}),
            "invoice_prefix": forms.TextInput(attrs={"class": "settings-input"}),
            "vat_registered": forms.CheckboxInput(attrs={"class": "settings-checkbox"}),
            "tax_rate": forms.NumberInput(attrs={"class": "settings-input", "min": "0", "max": "100", "step": "0.01"}),
            "tax_inclusive": forms.CheckboxInput(attrs={"class": "settings-checkbox"}),
            "discount_approval_limit": forms.NumberInput(attrs={"class": "settings-input", "min": "0", "max": "100", "step": "0.01"}),
            "allow_out_of_stock_sales": forms.CheckboxInput(attrs={"class": "settings-checkbox"}),
        }

    def clean_tax_rate(self):
        rate = self.cleaned_data["tax_rate"]
        if rate < 0 or rate > 100:
            raise forms.ValidationError("Enter a VAT rate between 0 and 100.")
        return rate

    def clean_discount_approval_limit(self):
        limit = self.cleaned_data["discount_approval_limit"]
        if limit < 0 or limit > 100:
            raise forms.ValidationError("Enter a discount approval limit between 0 and 100%.")
        return limit


class PaymentSettingsForm(forms.ModelForm):
    accepted_payment_methods = forms.MultipleChoiceField(
        choices=[
            ("CASH", "Cash"),
            ("M-PESA", "M-Pesa"),
            ("CARD", "Card"),
            ("BANK", "Bank"),
            ("CREDIT", "Credit"),
        ],
        widget=forms.CheckboxSelectMultiple,
        required=False,
    )

    class Meta:
        model = BusinessSettings
        fields = [
            "accepted_payment_methods",
            "default_credit_period_days",
            "default_credit_limit",
        ]
        widgets = {
            "default_credit_period_days": forms.Select(
                attrs={"class": "settings-input"},
                choices=[(7, "7 days"), (14, "14 days"), (30, "30 days")],
            ),
            "default_credit_limit": forms.NumberInput(
                attrs={"class": "settings-input", "min": "0", "step": "0.01"},
            ),
        }

    def clean_default_credit_period_days(self):
        days = self.cleaned_data["default_credit_period_days"]
        if days not in {7, 14, 30}:
            raise forms.ValidationError("Choose 7, 14 or 30 days.")
        return days

    def clean_accepted_payment_methods(self):
        methods = self.cleaned_data["accepted_payment_methods"]
        if not methods:
            raise forms.ValidationError("Select at least one accepted payment method.")
        return methods


class NotificationSettingsForm(forms.ModelForm):
    class Meta:
        model = BusinessSettings
        fields = [
            "in_app_notifications", "email_notifications", "sms_notifications",
            "alert_low_stock", "alert_daily_summary", "alert_weekly_summary",
            "low_stock_days_threshold", "expense_increase_threshold",
            "quiet_hours_start", "quiet_hours_end",
        ]
        widgets = {
            "in_app_notifications": forms.CheckboxInput(attrs={"class": "settings-checkbox"}),
            "email_notifications": forms.CheckboxInput(attrs={"class": "settings-checkbox"}),
            "sms_notifications": forms.CheckboxInput(attrs={"class": "settings-checkbox"}),
            "alert_low_stock": forms.CheckboxInput(attrs={"class": "settings-checkbox"}),
            "alert_daily_summary": forms.CheckboxInput(attrs={"class": "settings-checkbox"}),
            "alert_weekly_summary": forms.CheckboxInput(attrs={"class": "settings-checkbox"}),
            "low_stock_days_threshold": forms.NumberInput(attrs={"class": "settings-input", "min": "1", "max": "90"}),
            "expense_increase_threshold": forms.NumberInput(attrs={"class": "settings-input", "min": "0", "max": "100", "step": "0.01"}),
            "quiet_hours_start": forms.TimeInput(attrs={"class": "settings-input", "type": "time"}),
            "quiet_hours_end": forms.TimeInput(attrs={"class": "settings-input", "type": "time"}),
        }

    def clean_expense_increase_threshold(self):
        threshold = self.cleaned_data["expense_increase_threshold"]
        if threshold < 0 or threshold > 100:
            raise forms.ValidationError("Enter a percentage between 0 and 100.")
        return threshold


class BusinessSettingsForm(forms.ModelForm):
    """Form for business settings."""
    
    class Meta:
        model = BusinessSettings
        exclude = ['business']
        widgets = {
            'invoice_prefix': forms.TextInput(attrs={'class': 'input-field'}),
            'invoice_footer': forms.Textarea(attrs={'class': 'input-field', 'rows': 2}),
            'invoice_tax_rate': forms.NumberInput(attrs={'class': 'input-field', 'step': '0.01'}),
            'invoice_terms': forms.Textarea(attrs={'class': 'input-field', 'rows': 2}),
            'receipt_footer': forms.Textarea(attrs={'class': 'input-field', 'rows': 2}),
            'show_stock_on_receipt': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
            'email_notifications': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
            'sms_notifications': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
            'alert_low_stock': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
            'alert_daily_summary': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
            'alert_weekly_summary': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
            'tax_enabled': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
            'tax_rate': forms.NumberInput(attrs={'class': 'input-field', 'step': '0.01'}),
            'tax_inclusive': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
            'email_sender': forms.EmailInput(attrs={'class': 'input-field'}),
            'email_subject_prefix': forms.TextInput(attrs={'class': 'input-field'}),
            'auto_backup': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
            'backup_frequency': forms.Select(attrs={'class': 'input-field'}),
        }

class BusinessBranchForm(forms.ModelForm):
    """Form for business branches."""
    
    class Meta:
        model = BusinessBranch
        fields = [
            'name', 'address', 'city', 'county',
            'phone_number', 'email', 'is_main',
            'latitude', 'longitude', 'operating_hours'
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': 'input-field'}),
            'address': forms.Textarea(attrs={'class': 'input-field', 'rows': 2}),
            'city': forms.TextInput(attrs={'class': 'input-field'}),
            'county': forms.TextInput(attrs={'class': 'input-field'}),
            'phone_number': forms.TextInput(attrs={'class': 'input-field'}),
            'email': forms.EmailInput(attrs={'class': 'input-field'}),
            'is_main': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
            'latitude': forms.NumberInput(attrs={'class': 'input-field', 'step': '0.0000001'}),
            'longitude': forms.NumberInput(attrs={'class': 'input-field', 'step': '0.0000001'}),
            'operating_hours': forms.Textarea(attrs={'class': 'input-field', 'rows': 3, 'placeholder': 'JSON format for operating hours'}),
        }