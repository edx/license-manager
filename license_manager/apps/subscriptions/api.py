"""
Python APIs exposed by the Subscriptions app to other in-process apps.
"""
import logging
from uuid import uuid4

from django.db import transaction
from requests.exceptions import HTTPError

from license_manager.apps.api_client.enterprise import EnterpriseApiClient
from license_manager.apps.subscriptions import event_utils

from .constants import (
    ACTIVATED,
    ASSIGNED,
    REVOCABLE_LICENSE_STATUSES,
    REVOKED,
    UNASSIGNED,
    LicenseActionSource,
    LicenseActionType,
    LicenseActorType,
    LicenseTypesToRenew,
    SegmentEvents,
)
from .exceptions import (
    CustomerAgreementError,
    LicenseRevocationError,
    RenewalProcessingError,
    UnprocessableSubscriptionPlanFreezeError,
)
from .models import License, LicenseAction, SubscriptionPlan
from .utils import localized_utcnow


logger = logging.getLogger(__name__)


def revoke_license(user_license):
    """
    Revoke a License.

    Arguments:
        user_license (License): The License to be revoked
    """
    # Number of revocations remaining can become negative if revoke max percentage is decreased
    is_revocation_cap_enabled = user_license.subscription_plan.is_revocation_cap_enabled
    revoke_limit_reached = not user_license.subscription_plan.has_revocations_remaining
    # Revocation of ASSIGNED licenses is not limited
    if revoke_limit_reached and user_license.status == ACTIVATED:
        raise LicenseRevocationError(
            user_license.uuid,
            "License revocation limit has been reached."
        )

    if user_license.status not in REVOCABLE_LICENSE_STATUSES:
        raise LicenseRevocationError(
            user_license.uuid,
            "License with status of {license_status} cannot be revoked.".format(
                license_status=user_license.status
            )
        )

    if user_license.status == ACTIVATED and is_revocation_cap_enabled:
        # Revocation only counts against the limit for ACTIVATED licenses
        user_license.subscription_plan.num_revocations_applied += 1
        user_license.subscription_plan.save()

    original_status = user_license.status
    user_license.revoke()
    # Create new license to add to the unassigned license pool
    user_license.subscription_plan.increase_num_licenses(1)

    return {
        'revoked_license': user_license,
        'original_status': original_status
    }


def renew_subscription(
    subscription_plan_renewal,
    is_auto_renewed=False,
    actor_type=LicenseActorType.SYSTEM,
    actor_lms_user_id=None,
    source=LicenseActionSource.RENEWAL_JOB,
    correlation_id=None,
    merge_existing_licenses=False,
):
    """
    Renew the subscription plan.

    By default the renewed plan must not hold any assigned, activated or revoked licenses yet. With
    ``merge_existing_licenses``, it may: a self-service trial's paid plan can get licenses assigned while
    the first payment is retried, before this renewal runs. Learners who already hold a license in the
    renewed plan keep it instead of getting a second one, and the renewed plan's assigned and activated
    licenses plus the copied ones must still fit within ``number_of_licenses``.
    """
    original_plan = subscription_plan_renewal.prior_subscription_plan
    original_licenses = _original_licenses_to_copy(
        original_plan,
        subscription_plan_renewal.license_types_to_copy,
    )

    if subscription_plan_renewal.number_of_licenses < len(original_licenses):
        raise RenewalProcessingError("Cannot renew for fewer than the number of original activated licenses.")

    future_plan = subscription_plan_renewal.renewed_subscription_plan
    if not future_plan:
        # create the renewed plan
        future_plan = SubscriptionPlan(
            title=subscription_plan_renewal.get_renewed_plan_title(),
            start_date=subscription_plan_renewal.effective_date,
            expiration_date=subscription_plan_renewal.renewed_expiration_date,
            enterprise_catalog_uuid=original_plan.enterprise_catalog_uuid,
            customer_agreement=original_plan.customer_agreement,
            is_active=original_plan.is_active,
            salesforce_opportunity_line_item=subscription_plan_renewal.salesforce_opportunity_id,
            product_id=original_plan.product_id,
            is_revocation_cap_enabled=subscription_plan_renewal.prior_subscription_plan.is_revocation_cap_enabled,
            revoke_max_percentage=subscription_plan_renewal.prior_subscription_plan.revoke_max_percentage,
            for_internal_use_only=subscription_plan_renewal.prior_subscription_plan.for_internal_use_only,
        )

    with transaction.atomic():
        # When creating SubscriptionPlans in Django admin, we create enough
        # Licenses associated with it to satisfy the "num_licenses" form field.
        # If a user enters a non-zero number in this field while setting up a new
        # SubscriptionPlanRenewal (i.e. so that there's an existant plan to renew
        # into), we'll have to modify existing Licenses in the renewed plan.
        # Read the renewed plan's licenses under row locks, in the same transaction that changes them, so a
        # license revoked meanwhile (revocation doesn't take the plan's assignment lock) isn't matched, then
        # reactivated or linked as a renewed license, from a stale read.
        licenses_for_renewal = list(future_plan.licenses.select_for_update())

        merged_future_licenses, merged_license_pairs = [], []
        if merge_existing_licenses:
            original_licenses, merged_future_licenses, merged_license_pairs = _merge_existing_future_licenses(
                original_licenses, licenses_for_renewal, future_plan,
            )
            num_held_licenses = sum(
                1 for _license in licenses_for_renewal if _license.status in (ASSIGNED, ACTIVATED)
            )
            if num_held_licenses + len(original_licenses) > subscription_plan_renewal.number_of_licenses:
                raise RenewalProcessingError(
                    f"Renewal ID {subscription_plan_renewal.id} can't be processed; the renewed plan's "
                    f"{num_held_licenses} assigned/activated licenses plus the {len(original_licenses)} licenses "
                    f"to copy exceed the {subscription_plan_renewal.number_of_licenses} renewed licenses."
                )
        # Are there any licenses in the renewed plan that aren't UNASSIGNED?
        # because there shouldn't be
        elif any(_license.status != UNASSIGNED for _license in licenses_for_renewal):
            raise RenewalProcessingError(
                f"Renewal ID {subscription_plan_renewal.id} can't be processed; there are existing licenses "
                "in the renewed plan that are activated/assigned/revoked."
            )

        # Revoked licenses are not counted: revoking a license adds an unassigned one in its place.
        if sum(1 for _license in licenses_for_renewal if _license.status != REVOKED) > \
                subscription_plan_renewal.number_of_licenses:
            raise RenewalProcessingError("More licenses exist than were requested to be renewed.")

        future_plan.save()
        License.bulk_update(merged_future_licenses, ['status', 'lms_user_id', 'activation_date'])
        License.bulk_update([original for original, _ in merged_license_pairs], ['renewed_to'])
        future_plan.increase_num_licenses(
            subscription_plan_renewal.number_of_licenses - future_plan.num_licenses
        )

        _renew_all_licenses(
            original_licenses,
            future_plan,
            is_auto_renewed,
            subscription_plan_renewal,
            actor_type=actor_type,
            actor_lms_user_id=actor_lms_user_id,
            source=source,
            correlation_id=correlation_id,
            merged_license_pairs=merged_license_pairs,
        )

        if original_plan.should_auto_apply_licenses:
            customer_agreement_id = original_plan.customer_agreement_id

            if subscription_plan_renewal.disable_auto_apply_licenses:
                toggle_auto_apply_licenses(customer_agreement_id, None)
            else:
                toggle_auto_apply_licenses(customer_agreement_id, future_plan.uuid)

        subscription_plan_renewal.renewed_subscription_plan = future_plan
        subscription_plan_renewal.processed = True
        subscription_plan_renewal.processed_datetime = localized_utcnow()
        subscription_plan_renewal.save()


def _renew_all_licenses(
    original_licenses,
    future_plan,
    is_auto_renewed,
    subscription_plan_renewal,
    actor_type,
    actor_lms_user_id,
    source,
    correlation_id,
    merged_license_pairs=(),
):
    """
    Copy ``original_licenses`` into the future plan's unassigned licenses. Does a bulk update of
    the renewed licenses.

    ``merged_license_pairs`` are (original license, renewed-plan license) pairs already linked by
    ``_merge_existing_future_licenses``; they're not copied, but get the same audit rows and events.

    Raises:
        RenewalProcessingError: if the future plan has fewer unassigned licenses than ``original_licenses``,
            e.g. because a license was assigned after the renewal was validated. The caller's transaction
            then rolls back, rather than silently leaving learners out of the renewal.
    """
    future_licenses = []
    renewed_license_pairs = []

    if not correlation_id:
        correlation_id = str(uuid4())

    unassigned_licenses = list(future_plan.licenses.filter(status=UNASSIGNED)[:len(original_licenses)])
    if len(unassigned_licenses) < len(original_licenses):
        raise RenewalProcessingError(
            f"Renewal ID {subscription_plan_renewal.id} can't be processed; the renewed plan has "
            f"{len(unassigned_licenses)} unassigned licenses for the {len(original_licenses)} licenses to copy."
        )

    for original_license, future_license in zip(original_licenses, unassigned_licenses):
        future_license.status = original_license.status
        future_license.user_email = original_license.user_email
        future_license.lms_user_id = original_license.lms_user_id
        future_license.activation_key = original_license.activation_key
        future_license.assigned_date = localized_utcnow()
        if original_license.status == ACTIVATED:
            future_license.activation_date = future_plan.start_date

        future_licenses.append(future_license)
        renewed_license_pairs.append((original_license, future_license))
        original_license.renewed_to = future_license
    License.bulk_update(
        future_licenses,
        ['status', 'user_email', 'lms_user_id', 'activation_key', 'activation_date', 'assigned_date'],
    )
    License.bulk_update(
        original_licenses,
        ['renewed_to'],
    )
    merged_license_pairs = list(merged_license_pairs)
    merged_future_licenses = [future_license for _, future_license in merged_license_pairs]

    try:
        with transaction.atomic():
            LicenseAction.objects.bulk_create([
                LicenseAction(
                    license=future_license,
                    subscription_plan=future_plan,
                    enterprise_customer_uuid=future_plan.enterprise_customer_uuid,
                    action_type=LicenseActionType.RENEWED,
                    actor_type=actor_type,
                    actor_lms_user_id=actor_lms_user_id,
                    learner_lms_user_id=future_license.lms_user_id,
                    learner_email=future_license.user_email,
                    source=source,
                    correlation_id=correlation_id,
                    metadata={
                        'renewal_id': subscription_plan_renewal.id,
                        'prior_subscription_plan_uuid': str(
                            subscription_plan_renewal.prior_subscription_plan.uuid
                        ),
                        'renewed_subscription_plan_uuid': str(future_plan.uuid),
                        'original_license_uuid': str(original_license.uuid),
                        'original_status': original_license.status,
                        'is_auto_renewed': is_auto_renewed,
                        'merged_into_existing_license': is_merged,
                    },
                )
                for (original_license, future_license), is_merged in (
                    [(pair, False) for pair in renewed_license_pairs]
                    + [(pair, True) for pair in merged_license_pairs]
                )
            ])
    except Exception:  # pylint: disable=broad-except
        logger.exception(
            'Failed to write renewed LicenseAction rows for renewal %s; continuing renewal flow.',
            subscription_plan_renewal.id,
        )

    event_utils.track_license_changes(future_licenses + merged_future_licenses, SegmentEvents.LICENSE_RENEWED, {
        'is_auto_renewed': is_auto_renewed
    })


def _merge_existing_future_licenses(original_licenses, future_licenses, future_plan):
    """
    Match original licenses to the assigned or activated licenses their learners already hold in the
    renewed plan (by LMS user id, then email), and link each matched original license to that license
    instead of copying it. A learner activated in the original plan but only assigned in the renewed one
    has the activation carried over, so they keep access without activating again. A learner who holds no
    license there but whose license there was revoked is neither linked nor copied: the admin's revocation
    stands, and the original license's ``renewed_to`` stays unset.

    Changes the matched licenses in memory only; the caller saves them.

    Returns:
        tuple: (original licenses still to copy, renewed-plan licenses to save,
                matched (original license, renewed-plan license) pairs, whose original licenses the caller saves)
    """
    held_by_user_id, held_by_email = {}, {}
    revoked_by_user_id, revoked_by_email = {}, {}
    for future_license in future_licenses:
        if future_license.status in (ASSIGNED, ACTIVATED):
            by_user_id, by_email = held_by_user_id, held_by_email
        elif future_license.status == REVOKED:
            by_user_id, by_email = revoked_by_user_id, revoked_by_email
        else:
            continue
        if future_license.lms_user_id:
            by_user_id[future_license.lms_user_id] = future_license
        if future_license.user_email:
            by_email[future_license.user_email.lower()] = future_license

    licenses_to_copy, future_licenses_to_save, merged_license_pairs = [], [], []
    for original_license in original_licenses:
        # A held license wins over a revoked one, so a learner revoked and then assigned again still merges.
        held_license = _match_learner_license(original_license, held_by_user_id, held_by_email)
        if not held_license:
            revoked_license = _match_learner_license(original_license, revoked_by_user_id, revoked_by_email)
            if revoked_license:
                # The admin revoked this learner in the renewed plan; don't give them a license back.
                logger.info(
                    'Not renewing license %s into plan %s: its learner was revoked there (license %s).',
                    original_license.uuid, future_plan.uuid, revoked_license.uuid,
                )
            else:
                licenses_to_copy.append(original_license)
            continue

        # renewed_to is one-to-one, so a renewed-plan license can be matched only once.
        held_by_user_id.pop(held_license.lms_user_id, None)
        held_by_email.pop((held_license.user_email or '').lower(), None)

        if original_license.status == ACTIVATED and held_license.status == ASSIGNED:
            held_license.status = ACTIVATED
            held_license.lms_user_id = original_license.lms_user_id
            held_license.activation_date = future_plan.start_date
            future_licenses_to_save.append(held_license)
        original_license.renewed_to = held_license
        merged_license_pairs.append((original_license, held_license))

    return licenses_to_copy, future_licenses_to_save, merged_license_pairs


def _match_learner_license(original_license, licenses_by_user_id, licenses_by_email):
    """
    Returns the license in ``licenses_by_user_id``/``licenses_by_email`` that belongs to the original license's
    learner, matched by LMS user id, then by email ignoring case; or None.
    """
    if original_license.lms_user_id and original_license.lms_user_id in licenses_by_user_id:
        return licenses_by_user_id[original_license.lms_user_id]
    if not original_license.user_email:
        return None
    email_match = licenses_by_email.get(original_license.user_email.lower())
    # Two different known LMS user ids are two learners, even with the same email.
    if email_match and (
        original_license.lms_user_id is None
        or email_match.lms_user_id is None
        or original_license.lms_user_id == email_match.lms_user_id
    ):
        return email_match
    return None


def _original_licenses_to_copy(original_plan, license_types_to_copy):
    """
    Returns a list of licenses to copy from an original plan to
    a future plan as part of the renewal process.
    """
    if license_types_to_copy == LicenseTypesToRenew.NOTHING:
        return []

    license_status_kwargs = {}
    if license_types_to_copy == LicenseTypesToRenew.ASSIGNED_AND_ACTIVATED:
        license_status_kwargs = {'status__in': (ASSIGNED, ACTIVATED)}
    elif license_types_to_copy == LicenseTypesToRenew.ACTIVATED:
        license_status_kwargs = {'status': ACTIVATED}

    return list(original_plan.licenses.filter(**license_status_kwargs))  # pylint: disable=possibly-used-before-assignment


def delete_unused_licenses_post_freeze(subscription_plan):
    """
    Processes a "freeze" request on a SubscriptionPlan. Any unassigned licenses will be deleted, but
    licenses in other states (e.g., activated, assigned, revoked) will persist.

    The ability for a Subscription Plan to be "frozen" relies on a configurable toggle.
    """
    if not subscription_plan.can_freeze_unused_licenses:
        raise UnprocessableSubscriptionPlanFreezeError(
            f"Cannot freeze {subscription_plan}. The plan does not support freezing unused licenses."
        )
    subscription_plan.unassigned_licenses.delete()
    subscription_plan.last_freeze_timestamp = localized_utcnow()
    subscription_plan.save()


def sync_agreement_with_enterprise_customer(customer_agreement):
    """
    Syncs any updates made to the enterprise customer slug or name as returned by the
    ``EnterpriseApiClient`` with the specified ``CustomerAgreement``.
    """
    try:
        customer_data = EnterpriseApiClient().get_enterprise_customer_data(
            customer_agreement.enterprise_customer_uuid,
        )
        customer_agreement.enterprise_customer_slug = customer_data.get('slug')
        customer_agreement.enterprise_customer_name = customer_data.get('name')
        customer_agreement.save()
    except HTTPError as exc:
        error_message = (
            'Could not fetch customer fields from the enterprise API: {}'.format(exc)
        )
        raise CustomerAgreementError(error_message) from exc


def toggle_auto_apply_licenses(customer_agreement_uuid, subscription_uuid):
    """
    Turn auto apply licenses on for the subscription with the given uuid and off for all other
    auto-applied plans in the given customer agreement. If subscription_uuid is empty or None, turn auto apply licenses
    off for the current plan.

    """
    for plan in SubscriptionPlan.objects.filter(
        customer_agreement_id=customer_agreement_uuid,
        should_auto_apply_licenses=True
    ):
        plan.should_auto_apply_licenses = False
        plan.save()

    if not subscription_uuid:
        return

    subscription_plan = SubscriptionPlan.objects.get(uuid=subscription_uuid)
    subscription_plan.should_auto_apply_licenses = True
    subscription_plan.save()
