// Google's Identity Services client is global to the current page.
// Keep one initialization and route credentials only to the currently open modal.
let initializedClient = null;
let activeHandler = null;

export function mountGoogleButton(client, element, clientId, onCredential) {
  if (!client || !element) return null;
  if (initializedClient !== client) {
    client.initialize({
      client_id: clientId,
      use_fedcm_for_button: true,
      callback: (response) => activeHandler?.(response),
    });
    initializedClient = client;
  }
  activeHandler = onCredential;
  try {
    element.innerHTML = '';
    client.renderButton(element, {
      theme: 'filled_black',
      size: 'large',
      width: 320,
      text: 'continue_with',
    });
  } catch (error) {
    if (activeHandler === onCredential) activeHandler = null;
    throw error;
  }
  return () => {
    if (activeHandler === onCredential) activeHandler = null;
  };
}
