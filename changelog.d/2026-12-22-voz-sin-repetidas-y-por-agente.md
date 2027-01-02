## Notas de voz: sin repetidas, por agente y con costo real (2026-12-22)

- WhatsApp por QR: un envío que tardaba más de 5 s se daba por fallido y se mandaba otra vez al minuto (la nota de voz
  llegaba dos veces y se cobraba dos veces). Ahora se espera la confirmación completa, el conector reconoce el
  reintento de algo que ya mandó y la nota no se vuelve a sintetizar.
- Voz por agente: solo responde con voz el agente que tiene la habilidad; al quitarla deja de hacerlo al instante.
- Basta una nota de voz entre los mensajes seguidos del cliente para poder contestar con voz, aunque el último sea texto.
- Transcribir con OpenAI (`gpt-4o-*-transcribe`) ya no se registra con costo 0: la duración se mide del propio audio.
