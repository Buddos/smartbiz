from django import forms

from .models import Customer, CustomerFeedback


class CustomerForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = [
            "name", "phone", "email", "customer_tier", "credit_limit", "address",
            "notes", "is_active", "message_consent", "preferred_language",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"class": "input-field"}),
            "phone": forms.TextInput(attrs={"class": "input-field"}),
            "email": forms.EmailInput(attrs={"class": "input-field"}),
            "customer_tier": forms.TextInput(attrs={
                "class": "input-field", "placeholder": "e.g. Gold or Tier A",
            }),
            "credit_limit": forms.NumberInput(attrs={
                "class": "input-field", "min": "0", "step": "0.01",
            }),
            "address": forms.Textarea(attrs={"class": "input-field", "rows": 2}),
            "notes": forms.Textarea(attrs={"class": "input-field", "rows": 2}),
            "message_consent": forms.CheckboxInput(attrs={"class": "form-checkbox"}),
            "preferred_language": forms.Select(attrs={"class": "input-field"}),
            "is_active": forms.CheckboxInput(attrs={"class": "form-checkbox"}),
        }


class CustomerFeedbackForm(forms.ModelForm):
    class Meta:
        model = CustomerFeedback
        fields = ["rating", "comment"]
        widgets = {
            "rating": forms.NumberInput(attrs={"class": "input-field", "min": 1, "max": 5}),
            "comment": forms.Textarea(attrs={"class": "input-field", "rows": 3}),
        }
