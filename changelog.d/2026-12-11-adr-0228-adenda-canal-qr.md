## ADR-0228 (adenda): canal QR solo con vínculo por código

- **Solo documentación, sin código.** Comprobado en `develop` y en test: ≈ 19 % de los remitentes del canal QR llega como LID (14 o 15 dígitos, no un teléfono) porque falta `SenderAlt`, y el conector los guarda como si fueran teléfono.
- Decisión del dueño (2026-12-10): en una conexión restringida el canal QR se admite solo con vínculo por código; el alta por número se rechaza en QR. Meta, Twilio y Telegram no cambian.
