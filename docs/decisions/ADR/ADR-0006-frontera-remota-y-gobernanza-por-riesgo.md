# ADR-0006: Frontera Remota de Custodia, Consola Única y Gobernanza Graduada por Riesgo

- **Fecha:** 2026-12-18
- **Estado:** Aprobado (en implantación progresiva por fases)
- **Relación con ADRs previos:** Extiende `ADR-0001`, `ADR-0002`, `ADR-0003`, `ADR-0004` y `ADR-0005`.

## Contexto

La auditoría técnica de operación real (2026-12-18) identificó cuatro limitaciones estructurales en el despliegue inicial de `Owner Authorization` local:

1. **Perímetro compartido en la estación de desarrollo:** ejecutar agentes, API local, SQLite, `gh` con sesión de propietario y secretos en la misma cuenta interactiva de Windows impide que la firma local aísle realmente frente a un agente comprometido.
2. **Fricción uniforme desproporcionada:** exigir doble firma FIDO2 local + reto SHA de 12 caracteres para cambios de riesgo bajo (documentación, manuales, tests) induce a puentear el flujo con `gh pr merge`.
3. **Duplicación de consola:** mantener `desktop_console/` dentro de `Autonomous-AI-Dev-Infrastructure` y `console/` en `Console-AI-Dev-Infrastructure` genera deriva y doble mantenimiento.
4. **Trazabilidad efímera:** almacenar el registro autoritativo de autorizaciones únicamente en un SQLite local no satisface durabilidad ni auditabilidad continua AI-GRC.

## Decisión

1. **Consola única:** `SADOCKDOG/Console-AI-Dev-Infrastructure` es el único repositorio oficial de la Consola Desktop. Se retira `desktop_console/` de `Autonomous-AI-Dev-Infrastructure`.
2. **Gobernanza graduada en 3 niveles de riesgo:**
   - **Nivel 1 (Bajo — manuales, docs, tests):** CI verde obligatoria + 1 aprobación estándar en GitHub PR.
   - **Nivel 2 (Medio — lógica de dominio, vistas, servicios, KB):** CI verde + CodeQL + revisión explícita del propietario vía `CODEOWNERS`.
   - **Nivel 3 (Alto — `.github/workflows/**`, seguridad/autorización, pagos, compilación de tiendas, `sw.js`, `wrangler.toml`):** CI verde + CodeQL + **GitHub Environment protegido** (aprobación del propietario con Passkey/FIDO2 nativo) + ejecución remota mediante **GitHub App dedicada** (`GitHubAppMergeExecutor` / workflow DOI) con precondición `HEAD SHA`.
3. **Frontera remota y segregación de credenciales:** las credenciales de merge sobre `master`/`main`, despliegue de Workers y firma de tiendas residen exclusivamente en entornos remotos protegidos (GitHub Secrets / GitHub App) o fuera del alcance de los agentes. La sesión de agentes en la estación local opera con permisos restringidos (push solo a ramas `feat/*`/`fix/*`/`docs/*`/`chore/*`/`codex/*` y apertura de PRs).
4. **Trazabilidad inmutable:** GitHub (PR, checks, approvals, merge SHA) + registro automático JSON en `Autonomous-Doc-Compliance/evidence/` constituyen la evidencia autoritativa AI-GRC. El SQLite local de `OwnerAuthorizationService` queda como estado de desarrollo/simulación y caché operativa local.

## Consecuencias

- **Positivas:** seguridad física real (no dependiente de ACL locales en el mismo usuario), drástica reducción de fricción en cambios cotidianos, eliminación de código duplicado y trazabilidad automática sin actas manuales atrasadas.
- **Compromisos:** requiere provisión por parte del propietario de la GitHub App dedicada, GitHub Environments protegidos y sustitución del token `gh` local por uno restringido para agentes (Fase 4 del plan v2).
