# Necesito un programa que reciba información, ya sea texto plano, link a web o ar

> Generado por SDD Multi-Agente · 2026-06-25 19:03 UTC

---

# Diseño del Sistema

## Etapa 1: Recepción de Información del Usuario

**Descripción:** Esta etapa se encarga de recibir la información que el usuario proporciona, ya sea texto plano, un enlace a un artículo o una idea simple. Se validará que la entrada sea del tipo esperado y se preparará para el siguiente procesamiento.
[Fuente de outputs]: Los genera el agente

**Confianza:** 75%

**Inputs:**
  - `user_input`: str
  - `input_type`: str

**Outputs:**
  - `validated_input`: str
  - `input_category`: str

**Constraints / campos autogenerados:**
  - validated_input
  - input_category


---

## Etapa 2: Clasificación de la Información

**Descripción:** En esta etapa, el sistema clasifica la información recibida en categorías específicas, como historia, finanzas o legales, basándose en el contenido del texto o enlace proporcionado por el usuario.
[Fuente de outputs]: Lo genera el agente

**Confianza:** 75%

**Inputs:**
  - `validated_input`: str
  - `input_category`: str

**Outputs:**
  - `classified_data`: object

**Constraints / campos autogenerados:**
  - classified_data


---

## Etapa 3: Diseño del Esquema de Base de Datos

**Descripción:** Esta etapa se encarga de diseñar el esquema de la base de datos PostgreSQL que se utilizará para almacenar la información clasificada. Se definirán las tablas, relaciones y tipos de datos necesarios.
[Fuente de outputs]: Lo genera el agente

**Confianza:** 75%

**Inputs:**
  - `classified_data`: object

**Outputs:**
  - `schema_definition`: object

**Constraints / campos autogenerados:**
  - schema_definition


---

## Etapa 4: Creación de la Base de Datos

**Descripción:** En esta etapa, se crea la base de datos en PostgreSQL utilizando el esquema diseñado previamente. Se establecerán las conexiones necesarias y se ejecutarán las instrucciones para crear las tablas y relaciones.
[Fuente de outputs]: Los genera el agente

**Confianza:** 75%

**Inputs:**
  - `schema_definition`: object

**Outputs:**
  - `db_connection`: object
  - `database_status`: str

**Constraints / campos autogenerados:**
  - db_connection
  - database_status


---

## Etapa 5: Almacenamiento de Información Clasificada

**Descripción:** Esta etapa se encarga de almacenar la información clasificada en la base de datos creada. Se insertarán los datos en las tablas correspondientes y se confirmará el estado de la operación.

**Confianza:** 95%

**Inputs:**
  - `classified_data`: object
  - `db_connection`: object

**Outputs:**
  - `insert_status`: str

**Constraints / campos autogenerados:**
  - insert_status

