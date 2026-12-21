# Política de Compras Corporativa

## 1.1 Alcance y equipamiento habilitado

Esta política ficticia regula las solicitudes de compra de equipamiento corporativo estándar, como notebooks, procesadas a través del orquestador de compras. En este entorno de demostración todos los precios, proveedores y órdenes son sintéticos y no existe integración con un ERP ni ejecución de pagos reales.

## 1.2 Criterio de selección de ofertas

Entre los proveedores homologados que cumplan simultáneamente el presupuesto máximo y el plazo de entrega requerido, el orquestador recomienda la oferta de menor precio total en USD. En caso de empate en precio total, se prioriza el menor plazo de entrega y luego el orden alfabético del nombre del proveedor.

## 1.3 Separación de funciones y prohibición de autoaprobación

El comprador que genera una solicitud de compra no puede aprobarla ni rechazarla bajo ninguna circunstancia, aun si su cuenta cambia de rol con posterioridad. La revisión humana debe ser realizada siempre por una identidad distinta con rol de aprobador autorizado.

## 1.4 Emisión de órdenes y carácter asesor del asistente

Una orden de compra simulada solo puede emitirse después de que exista una aprobación registrada. La emisión es idempotente: repetir el pedido sobre la misma solicitud devuelve exactamente la misma orden sin duplicar el gasto. El asistente de políticas cumple un rol exclusivamente asesor y explicativo; las reglas deterministas del orquestador son las únicas que deciden cada transición.
