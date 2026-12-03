import secrets

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password, check_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import EmailMessage
from django.db import transaction
from django.utils import timezone

from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from ...models import EmailVerification
import hashlib

User = get_user_model()


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


class RegisterationSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        value = value.strip().lower()
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return value

    def create(self, validated_data):
        email = validated_data["email"]

        # Generate a 6-digit verification code
        code = str(secrets.randbelow(900000) + 100000)

        now = timezone.now()

        # Store the code as a hash
        verification = EmailVerification.objects.create(
            email=email,
            code_hash=make_password(code),
            expires_at=now + timedelta(minutes=10),
        )

        # Send verification email
        message = EmailMessage(
            subject="Verify your email",
            body=(
                f"Your verification code is: {code}\n"
                "This code expires in 10 minutes."
            ),
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[email],
        )

        try:
            message.send(fail_silently=False)
        except Exception:
            verification.delete()
            raise ValidationError(
                {"email": "Unable to send verification email. Please try again."}
            )

        return verification


class EmailVerificationSerializer(serializers.Serializer):
    email = serializers.EmailField()
    verify_code = serializers.CharField(max_length=6)
    registration_token = serializers.CharField(read_only=True)

    def to_representation(self, instance):
        return {
            "email": instance["email"],
            "registration_token": instance["registration_token"],
        }

    def validate_email(self, value):
        return value.strip().lower()

    def create(self, validated_data):
        email = validated_data["email"]
        code = validated_data["verify_code"]

        now = timezone.now()
        invalid_code = False

        with transaction.atomic():
            verification = (
                EmailVerification.objects.select_for_update()
                .filter(
                    email=email,
                    verified_at__isnull=True,
                    completed_at__isnull=True,
                )
                .order_by("-created_at")
                .first()
            )

            if verification is None:
                raise ValidationError({"email": "No pending verification was found."})

            if verification.expires_at <= now:
                raise ValidationError({"verify_code": "Verification code has expired."})

            if verification.attempts >= 5:
                raise ValidationError(
                    {"verify_code": "Too many verification attempts."}
                )

            verification.attempts += 1

            if not check_password(code, verification.code_hash):
                verification.save(update_fields=["attempts"])
                invalid_code = True
            else:
                registration_token = secrets.token_urlsafe(32)

                verification.verified_at = now
                verification.registration_token_hash = hash_token(registration_token)
                verification.registration_token_expires_at = now + timedelta(minutes=15)

                verification.save(
                    update_fields=[
                        "attempts",
                        "verified_at",
                        "registration_token_hash",
                        "registration_token_expires_at",
                    ]
                )

        # Raise outside atomic so the failed attempt is not rolled back.
        if invalid_code:
            raise ValidationError({"verify_code": "Invalid verification code."})

        return {
            "email": email,
            "registration_token": registration_token,
        }


class CompleteRegistrationSerializer(serializers.Serializer):
    registration_token = serializers.CharField(
        write_only=True,
    )

    password = serializers.CharField(
        max_length=128,
        write_only=True,
        style={"input_type": "password"},
    )

    password2 = serializers.CharField(
        max_length=128,
        write_only=True,
        style={"input_type": "password"},
    )

    email = serializers.EmailField(read_only=True)

    def validate(self, attrs):
        if attrs["password"] != attrs["password2"]:
            raise serializers.ValidationError({"password2": "Passwords do not match."})

        token = attrs["registration_token"]
        token_hash = hash_token(token)

        matched_verification = EmailVerification.objects.filter(
            registration_token_hash=token_hash,
            verified_at__isnull=False,
            completed_at__isnull=True,
        ).first()

        if matched_verification is None:
            raise serializers.ValidationError(
                {"registration_token": "Invalid registration token."}
            )

        if (
            matched_verification.registration_token_expires_at is None
            or matched_verification.registration_token_expires_at <= timezone.now()
        ):
            raise serializers.ValidationError(
                {"registration_token": "Registration token has expired."}
            )

    def create(self, validated_data):
        verification_id = validated_data["verification_id"]
        password = validated_data["password"]
        token = validated_data["registration_token"]

        with transaction.atomic():
            verification = EmailVerification.objects.select_for_update().get(
                pk=verification_id
            )

            now = timezone.now()

            if (
                verification.verified_at is None
                or verification.completed_at is not None
                or verification.registration_token_expires_at is None
                or verification.registration_token_expires_at <= now
                or not secrets.compare_digest(
                    verification.registration_token_hash,
                    hash_token(token),
                )
            ):
                raise ValidationError(
                    {"registration_token": "Invalid or expired token."}
                )

            if User.objects.filter(email__iexact=verification.email).exists():
                raise ValidationError(
                    {"email": "A user with this email already exists."}
                )

            user = User.objects.create_user(
                email=verification.email,
                password=password,
            )

            verification.completed_at = now
            verification.registration_token_hash = ""

            verification.save(
                update_fields=[
                    "completed_at",
                    "registration_token_hash",
                ]
            )

        return user


class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField(write_only=True, required=True)
    password1 = serializers.CharField(write_only=True, required=True)
    password2 = serializers.CharField(write_only=True, required=True)

    def validate_old_password(self, value):
        user = self.context["request"].user

        if not user.check_password(value):
            raise serializers.ValidationError("Old password is not correct.")

        return value

    def validate_password1(self, value):
        user = self.context["request"].user

        try:
            validate_password(value, user=user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

        return value

    def validate(self, attrs):
        if attrs["password1"] != attrs["password2"]:
            raise serializers.ValidationError(
                {"password2": "Password fields didn't match."}
            )

        return attrs

    def update(self, instance, validated_data):
        instance.set_password(validated_data["password1"])
        instance.save()
        return instance


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ("id", "email", "first_name", "last_name")
        read_only_fields = ("id", "email")


class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField()
