### Alta desde la landing: descripción del negocio en lugar del tipo

- El formulario público de alta acepta una **descripción** del negocio (10–500 caracteres; el formulario nuevo la exige, el servidor la deja opcional para la landing anterior) y el tipo de negocio pasa a ser opcional.
- La descripción se guarda en `business_description` del negocio nuevo (dato del dueño, nunca instrucción); sin tipo no se aplica preset y el alta sigue igual (`sin_vertical`).
