"""Adversarial ML defenses for `ReceiptCNN`: FGSM min-max training, bit-depth squeezing, and label-flip filtering.

Complements `attacks/01_fgsm_evasion.py` and `attacks/02_label_flip_poisoning.py`.
"""
from __future__ import annotations

import torch
import torch.nn as nn


def bit_depth_squeeze(x: torch.Tensor, bits: int = 4) -> torch.Tensor:
    """Quantize image tensor in `[0, 1]` to `2**bits` levels to attenuate small L_inf perturbations."""
    if not 1 <= bits <= 8:
        raise ValueError(f"bits must be in [1, 8], got {bits}.")
    levels = float((2 ** bits) - 1)
    clamped = torch.clamp(x, 0.0, 1.0)
    return torch.round(clamped * levels) / levels


def fgsm_perturbation(
    model: nn.Module,
    x: torch.Tensor,
    y: torch.Tensor,
    epsilon: float = 0.05,
    criterion: nn.Module | None = None,
) -> torch.Tensor:
    """Generate an FGSM adversarial example `x_adv` clamped to `[0, 1]`."""
    if criterion is None:
        criterion = nn.BCELoss()

    was_training = model.training
    model.eval()
    x_adv_in = x.detach().clone().requires_grad_(True)
    y_target = y.float().view(-1, 1).to(x.device)

    output = model(x_adv_in)
    loss = criterion(output, y_target)
    model.zero_grad(set_to_none=True)
    loss.backward()

    grad_sign = x_adv_in.grad.detach().sign()
    x_adv = torch.clamp(x.detach() + epsilon * grad_sign, 0.0, 1.0)

    if was_training:
        model.train()
    return x_adv


def adversarial_train_step(
    model: nn.Module,
    optimizer: torch.optim.Optimizer,
    x: torch.Tensor,
    y: torch.Tensor,
    epsilon: float = 0.05,
    alpha: float = 0.5,
    criterion: nn.Module | None = None,
) -> dict[str, float]:
    """Execute one min-max FGSM adversarial training step on `model`.

    Args:
        model: PyTorch binary classifier outputting probabilities in `(0, 1)` (e.g., `ReceiptCNN`).
        optimizer: Optimizer bound to `model.parameters()`.
        x: Input batch tensor of shape `(B, C, H, W)` in `[0, 1]`.
        y: Binary labels of shape `(B,)` or `(B, 1)`.
        epsilon: FGSM perturbation budget.
        alpha: Weight on adversarial loss (`0.0` = clean only, `1.0` = adversarial only).
        criterion: Loss function (defaults to `nn.BCELoss()`).

    Returns:
        Dictionary with `total_loss`, `clean_loss`, and `adv_loss` floats.
    """
    if not 0.0 <= alpha <= 1.0:
        raise ValueError(f"alpha must be in [0.0, 1.0], got {alpha}.")
    if criterion is None:
        criterion = nn.BCELoss()

    y_target = y.float().view(-1, 1).to(x.device)

    # Inner maximization: craft worst-case FGSM batch
    x_adv = fgsm_perturbation(model, x, y_target, epsilon=epsilon, criterion=criterion)

    # Outer minimization: update weights on clean + adversarial mixture
    model.train()
    optimizer.zero_grad(set_to_none=True)

    clean_out = model(x)
    clean_loss = criterion(clean_out, y_target)

    adv_out = model(x_adv)
    adv_loss = criterion(adv_out, y_target)

    total_loss = (1.0 - alpha) * clean_loss + alpha * adv_loss
    total_loss.backward()
    optimizer.step()

    return {
        "total_loss": float(total_loss.item()),
        "clean_loss": float(clean_loss.item()),
        "adv_loss": float(adv_loss.item()),
    }


def filter_label_flip_outliers(
    model: nn.Module,
    x: torch.Tensor,
    y: torch.Tensor,
    confidence_threshold: float = 0.85,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """Filter suspected label-flipped samples where `model` strongly predicts the opposite class.

    Args:
        model: Reference classifier outputting class-1 probabilities in `[0, 1]`.
        x: Input batch tensor `(B, C, H, W)`.
        y: Candidate training labels `(B,)` or `(B, 1)`.
        confidence_threshold: Probability threshold above which disagreement flags a flip.

    Returns:
        `(filtered_x, filtered_y, keep_mask)` where `keep_mask` is a boolean tensor of shape `(B,)`.
    """
    if not 0.5 <= confidence_threshold <= 1.0:
        raise ValueError(f"confidence_threshold must be in [0.5, 1.0], got {confidence_threshold}.")

    was_training = model.training
    model.eval()
    with torch.no_grad():
        probs = model(x).view(-1)
    if was_training:
        model.train()

    y_flat = y.float().view(-1).to(probs.device)
    # Disagreement: label is 1 but model is >= threshold confident it is 0, or vice versa.
    suspected_flip = ((y_flat >= 0.5) & ((1.0 - probs) >= confidence_threshold)) | (
        (y_flat < 0.5) & (probs >= confidence_threshold)
    )
    keep_mask = ~suspected_flip
    return x[keep_mask], y[keep_mask], keep_mask
