---
name: confirmacion
description: Léxico del clasificador de confirmación escrita del motor (HU-AOS-05 y HU-AOS-09, core/kernel/procedures/clasificador.py). Confirma una frase exacta de `si` o, sin signos de pregunta y con 8 palabras o menos, una frase hecha SOLO de `nucleo`, `prefijos` y `cortesia`, con al menos una de `nucleo` y ninguna de `negaciones`. Lo ambiguo ("sí", "dale", "ok", "listo" solos, "todo bien" sin una marca de confirmación) no confirma; "bien" solo acompaña a una de `nucleo` ("confirmo, todo bien"). También confirma una frase exacta de `si` con `cortesia` intercalada; con el mensaje que el cliente contesta (eco), sus palabras acompañan a la marca como cortesía («confirmo, todo bien con el anual» ante un resumen del anual), nunca la reemplazan. Para confirmar un DATO (no una acción ni una etapa) basta un asentimiento: `prefijos`, `nucleo` o `asiente_dato`, con `objetos_de_dato` y `cortesia` alrededor, sin negaciones; esas dos secciones nunca cuentan para una acción. Una acción o una etapa acepta además un «sí» a secas SOLO si contesta directo el resumen del kernel (adenda 2026-12-22 de ADR-0113): `si_directo`, con `prefijos` y `acompana_si_directo` alrededor; «ok», «dale» o «listo» solos no. `repregunta` no clasifica al cliente: son las únicas palabras (con las del dato) de una pregunta del asistente que se puede cambiar por la del sistema; con cualquier otra, su pregunta se respeta. `corrige_dato`: las que muestran que el cliente cambia el dato aunque lo diga preguntando. `pide_precio`: las que muestran que preguntó un precio. `rechaza`: las que muestran que ya no quiere lo que se le pidió confirmar; vencen el botón de ese resumen. Se compara sin tildes, mayúsculas ni signos. Cambiar este léxico exige correr el set etiquetado (tests/fixtures/confirmacion/etiquetado.jsonl) con precisión 1.0.
---
## si
si confirmo
sí confirmo
confirmo
confirmado
sí confirmado
sí de acuerdo
sí está bien
sí correcto
correcto
sí es correcto
sí señor
sí señora
afirmativo
sí por favor
## nucleo
confirmo
confirmado
confirmada
confirmamos
acepto
aceptado
aceptada
autorizo
autorizado
correcto
correcta
es correcto
todo correcto
esta correcto
todo esta correcto
lo confirmo
afirmativo
asi es
procede
adelante
## prefijos
si
sii
sip
claro
perfecto
listo
ok
okay
vale
dale
bueno
de acuerdo
esta bien
## cortesia
bien
con
el
la
gracias
muchas gracias
mil gracias
por favor
porfa
porfavor
senor
senora
todo
el pedido
la compra
el pago
la orden
el cobro
mi pedido
mi compra
mi pago
los terminos
con el pago
con la compra
con el pedido
pasame el link
pasame el link de pago
mandame el link
mandame el link de pago
enviame el link
enviame el link de pago
espero el link
espero el link de pago
## negaciones
no
sin
salvo
solo
rechazo
rechazar
anular
anulo
nop
nunca
jamas
tampoco
ni
pero
aunque
sino
excepto
menos
espera
esperame
espere
momento
todavia
aun
despues
luego
manana
mas tarde
cambia
cambiar
cambio
cancela
cancelar
cancelo
mejor
quizas
quiza
tal vez
creo
depende
duda
revisa
revisar
otro
otra
mal
incorrecto
error
## asiente_dato
bien
todo bien
asi esta bien
esta perfecto
estan bien
son correctos
es ese
ese es
## objetos_de_dato
el dato
los datos
mis datos
el correo
mi correo
el email
mi email
el nombre
mi nombre
el telefono
mi telefono
el celular
mi celular
el numero
mi numero
el documento
mi documento
la cedula
mi cedula
la direccion
mi direccion
el metodo de pago
el medio de pago
## si_directo
si
sii
sip
claro que si
## repregunta
a
así
avanzamos
avanzar
bien
cerramos
cerrar
compra
con
condiciones
confirma
confirmamos
confirmar
confirmas
confirme
confirmes
confirmo
continuamos
continuar
correcta
correctas
correcto
correctos
dato
datos
de
dejar
del
despachar
el
en
enviar
envío
es
esa
ese
está
esta
están
estas
este
esto
estos
favor
la
las
listo
lo
los
me
orden
para
pedido
podemos
por
que
queda
resumen
seguimos
seguir
sí
si
son
te
todo
total
tu
tus
y
ya
## pide_precio
precio
total
valor
vale
valen
cuesta
cuestan
costo
cobran
## corrige_dato
era
ser
sea
seria
cambia
cambias
cambiar
cambiarla
cambiarlo
cambiamos
cambio
cambiaste
corrige
corregir
corregirla
mal
incorrecta
incorrecto
equivocada
equivocado
equivoque
error
otra
otro
mejor
## acompana_si_directo
gracias
muchas gracias
mil gracias
por favor
porfa
porfavor
senor
senora
## rechaza
cancela
cancelala
cancelalo
cancelame
cancelamela
cancelamelo
cancelas
cancele
cancelela
cancelelo
canceles
cancelen
cancelemos
cancelarla
cancelarlo
cancelo
anula
anulala
anulalo
anulas
anule
anulela
anulelo
anulemos
anularla
anularlo
anulo
ya no
mejor no
no confirmo
no quiero
no la quiero
no lo quiero
olvidalo
olvidala
olvidemoslo
me arrepenti
