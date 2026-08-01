using Microsoft.Xrm.Sdk;
using System;

namespace MeuPrimeiroPlugin
{
    /// <summary>
    /// Plugin development guide: https://docs.microsoft.com/powerapps/developer/common-data-service/plug-ins
    /// Best practices and guidance: https://docs.microsoft.com/powerapps/developer/common-data-service/best-practices/business-logic/
    /// </summary>
    public class Plugin1 : PluginBase
    {
        public Plugin1(string unsecureConfiguration, string secureConfiguration)
            : base(typeof(Plugin1))
        {
            // TODO: Implement your custom configuration handling
            // https://docs.microsoft.com/powerapps/developer/common-data-service/register-plug-in#set-configuration-data
        }

        // Entry point for custom business logic execution
        // Registered for "contact" on two steps, PreOperation stage:
        //   - Create: no image (the row does not exist yet).
        //   - Update: with a PreImage aliased "PreImage" containing the "description" column.
        protected override void ExecuteDataversePlugin(ILocalPluginContext localPluginContext)
        {
            if (localPluginContext == null)
            {
                throw new ArgumentNullException(nameof(localPluginContext));
            }

            var context = localPluginContext.PluginExecutionContext;

            if (!context.InputParameters.Contains("Target") || !(context.InputParameters["Target"] is Entity))
            {
                return;
            }

            var entity = (Entity)context.InputParameters["Target"];

            if (entity.LogicalName != "contact")
            {
                return;
            }

            if (context.MessageName == "Create")
            {
                var firstName = entity.GetAttributeValue<string>("firstname") ?? "";
                entity["description"] = $"Contact created via plugin at {DateTime.UtcNow:u}. Hello, {firstName}!";

                localPluginContext.Trace($"Description filled in for contact '{firstName}'.");
            }
            else if (context.MessageName == "Update")
            {
                var previousDescription = "";
                if (context.PreEntityImages.Contains("PreImage") && context.PreEntityImages["PreImage"] is Entity preImage)
                {
                    previousDescription = preImage.GetAttributeValue<string>("description") ?? "";
                }

                entity["description"] = $"Updated via plugin at {DateTime.UtcNow:u}. Previous description: \"{previousDescription}\"";

                localPluginContext.Trace($"Contact updated. Previous description was: '{previousDescription}'.");
            }
        }
    }
}
